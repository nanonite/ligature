#!/usr/bin/env python3
"""The pipeline CLI entrypoint (plan.md §6.1, chainlink #37).

One command, invoked against a project workspace, spanning the whole
pipeline -- not a two-tool split between an LLM-run authoring session and a
separately-invoked deterministic tool. Reads the project structure
descriptor for all configuration.

Implemented now, against schemas that actually exist:
  draft     Stage 0/3 -- render a prompt template, dispatch to the
            configured one-shot LLM backend, stage the result as a draft.
            Never calls a backend for anything past this command.
  approve   The review/approval checkpoint (#39) -- the path that writes a
            single draft to its target path.
  approve-pair  The explicit transactional checkpoint for a new non-pairwise
            interaction and its protocol-debt record, whose cross-references
            require both artifacts to be accepted together.
  approve-exemption-pair  The same transactional bootstrap for a new
            interaction and a reviewed exemption covering it (chainlink #46,
            R2's exemption route) -- neither can be approved alone, since
            R2 requires an already-promoted exemption and the exemption's
            own cross-reference requires an already-promoted interaction.
  validate  Stage 4 (G1a/G1b/G2+) over boundary contracts (#9/#11) --
            fully deterministic, no LLM calls, by construction.
  validate-work-package  Stage 7's own schema + §10.1 checks (#14) over a
            work-package manifest. Standalone, not routed through
            draft/approve -- a manifest is machine-generated at Stage 7
            from already-promoted content, not LLM-drafted and
            human-reviewed the way a boundary contract is. G13 also
            requires the witness renderer implementation (chainlink
            #35, plan.md §16.5): scripts/witness_renderer.py and its
            direct helper scripts/xml_escape.py each need their own
            gate_integrity entry, protected_write_set coverage, and no
            allowed_write_set coverage -- unconditional for every
            manifest, project-agnostic.
  validate-promotion  Stage 4.5's schema + §7.1 checks (#15) over a
            promotion receipt: every artifact_manifest path is workspace-
            anchored, every declared hash is verified against the real
            file, the receipt is never in its own manifest, and no listed
            artifact carries a promotion_id back (references are
            one-way). A canonical crate-scoped witness spec (chainlink
            #35) is hashed with its promotion-digest instead -- a
            rendering-only output.render_hash change never revokes
            acceptance, a fixture or determinism.value_hash change
            still does. Standalone, not routed through draft/approve --
            the receipt's reviewer/accepted_at fields are top-level, not
            the nested review: {} shape approve() writes.
  accept-promotion  Stage 4.5's own generator (#45): loads the real
            project descriptor (--descriptor, same global flag every
            other command uses) and deterministically computes
            artifact_manifest (real file hashes), promotion_id (from
            `cluster` alone), and schema_versions -- the latter only
            after validating each accepted artifact against its own
            real per-kind validator WITH real cross-file context
            (interactions_by_id, R2's boundary/exemption coverage, G15's
            protocol-debt coverage, evidence ids -- the same context
            cmd_validate_interaction/cmd_validate_exemption/
            cmd_validate_protocol_debt build), so G2/G15/R2/G11/etc. run
            for real, fail-closed, not degraded to non-blocking info
            findings. Artifact kind is matched against the descriptor's
            own canonical directories, not merely a directory sharing a
            kind's basename -- "witness" is a recognized kind too
            (chainlink #35), and every declared (witness_required: true)
            feature's own genuinely valid, unambiguous witness spec
            (reusing G18/G19's own descriptor-backed discovery) must be
            in the accepted set or generation refuses outright.
            policy_version is read from the accepted
            policy document's own content (its exactly-one "Policy
            version: <name>@<major>.<minor>" marker line,
            docs/reliance-policy.template.md), not supplied as a
            free-form argument -- --policy-path names which accepted
            artifact to read it from. Validates the assembled receipt
            against validate-promotion's own real checks before writing
            anything, then appends the audit entry and swaps the receipt
            into place as one transaction (a failure on either side
            leaves neither behind) -- the dedicated acceptance operation
            this schema needs, since approve()'s nested review: {} write
            is incompatible with this schema's top-level reviewer/
            accepted_at and additionalProperties: false. Two guards run
            before anything is written (chainlink #82): a review-
            provenance check (every accepted artifact's own `review`
            block must match an entry in the approval audit log
            ci/results/review_log.jsonl) and the human-ruling gate
            (every manifest entry must carry a `ratified` human ruling
            over that exact version in ci/results/human_rulings.jsonl).
            See scripts/generate_promotion_receipt.py.
  record-ruling  The human-ruling gate's writer (chainlink #82): records
            an explicit, named human verdict -- `ratified` or
            `rejected` -- over an exact accepted-artifact set, with the
            hashes computed by the SAME manifest routine
            accept-promotion uses, appended to the workspace's
            ci/results/human_rulings.jsonl. `accept-promotion` refuses
            to mint a receipt until every artifact in its accepted set
            is covered by a `ratified` ruling over its current content
            -- the Stage 4.5 gate the provenance check cannot be, since
            an unattended agent can run `approve` itself and artifacts
            with no review block (evidence promoted outside any tool
            path) escape provenance entirely. Not a validation pass:
            kind validators still run at acceptance.
  decide-callsites  Stage 8A's human risk-tier writer (#211): takes a
            bulk decisions file, resolves every callsite_id against a
            currently valid C_static report (unknown, ambiguous or stale
            ids refuse the whole set before any write), writes
            risk_tier/risk_tier_source: human/risk_review with the
            rationale, and appends one hash-bound entry to
            ci/results/callsite_decisions.jsonl. `validate-callsites` G1b
            rejects a hand-set human tier with no matching entry. A human
            checkpoint: an agent must not run it on a human's behalf.
  validate-interaction  Stage 4's G1a/G1b/G2++/G15 over interaction (I)
            specs (#16/#17/#19): schema plus COMPUTED eligibility (plan.md
            §5.2) -- eligibility is derived from edge_class, never
            hand-set, and disagreement between the derived and stored
            value is rejected -- plus G15 (fail closed): a non-pairwise
            interaction with no valid protocol-debt record covering it is
            rejected, cross-referenced live against the crate's
            _protocol_debt/ directory.
  validate-exemption  Stage 4's G1a/G1b over boundary-required exemption
            objects (#16): schema plus naming (interaction_id == filename
            stem), plus G2 (chainlink #46): the named interaction must
            resolve to a real, promoted, boundary-required interaction --
            a dangling or ineligible reference is rejected outright, and
            never contributes to validate-interaction's own R2 coverage
            check either (same mechanism, not two).
  validate-protocol-debt  Stage 4's G1a/G1b over protocol-debt records
            (#19): schema plus naming plus interaction cross-reference --
            a debt record naming a nonexistent interaction, or one whose
            protocol_class is actually pairwise, is rejected, cross-
            referenced live against the crate's _interactions/ directory.
  validate-evidence  Stage 4's G1a/G1b over evidence records (#20):
            schema plus naming. Workspace-level, not crate-scoped (one
            evidence/ directory per workspace, not per crate). Never
            routed through draft/approve -- evidence carries no review
            block (plan.md §7.2's human-checkpoint list names
            "evidence-conflict resolution", not evidence itself).
  validate-conflict-resolution  Stage 4's G1a/G1b/G11 over evidence
            conflict-resolution records (#20): schema (incl. the
            status == resolved => resolution + review requirement),
            selected-authority membership in the record's own evidence
            list, a live dangling-evidence-reference check, and G11 --
            "only unresolved conflicts block" (plan.md §11's own words) --
            enforced directly, not deferred. Also workspace-level; IS
            routed through draft/approve, since it does carry a review
            block and is in §7.2's checkpoint list.
  validate-bridge  Stage 4's G1a/G1b/G2 over bridge specifications
            (plan.md §8.2/§8.3, chainlink #22): schema (incl. the typed
            bindings/premises/conclusion bridge_logic form, and the
            structural exclusion of "caller-postcondition" from
            available_contract_facts' role enum -- a caller postcondition
            only holds after the caller returns, so it can never be an
            available call-site fact) plus naming (bridge_id == filename
            stem, flat inside a crate's _bridges/ directory) plus
            self-contained consistency (callee_requirement must equal
            bridge_logic.conclusion.obligation_id -- the human-readable
            summary and the machine-checkable conclusion can never
            silently diverge) plus G2: boundary_id must resolve to a
            real, promoted boundary contract in the same crate, and
            callee_requirement must be one of that boundary's own
            callee_guarantees, plus the compilable fragment
            bridge_logic must lie inside (chainlink #112: premises
            are predicate applications only, bindings are
            snake_case). That last one used to be reachable only
            through G9's compile, so the swisstable-verus pilot
            drafted, approved and promoted six bridges G9 then
            refused; it is enforced here at draft and approve time
            instead, by the same verifier-independent compiler G9
            uses. Refusing an artifact is all this gate does with the
            fragment: RENDERING the harness, dispatching it and
            recording the verdict remain G9's.
  extract-c-static  Stage 8A's coarse C_static extractor (plan.md §9,
            chainlink #24): one report per descriptor crate into
            ci/results/c_static/<crate>.json -- a generated observation,
            never a spec under the protected crates/*/specs/**. Requires
            an explicit --target: C is configuration-relative, and an
            invented target makes R1's configuration comparison
            meaningless. Syntactic, so it only ever claims
            `discovered-lower-bound` -- a claim the schema itself binds
            to the extractor's backing.
  validate-callsites  Stage 8A's G1a/G1b over those reports:
            schema, naming (report_id == filename stem, flat inside
            c_static/), and RECOMPUTED callsite coverage -- the stored
            counts are never trusted, the same discipline G1b applies to
            computed eligibility in I. Workspace-level; carries no
            review block, so never routed through draft/approve.
  gate-r1-g16  Stage 8A's R1 + G16 (plan.md §9.1): realized calls
            reconciled against I within compatible configurations, and
            unresolved call sites risk-tiered -- critical/high block,
            medium is a human decision (exit 3, never a silent pass),
            low is a visible accepted limitation. Reports "all
            discovered call sites resolved", never "all call sites
            resolved".
  render-witness  Dispatch a witness's already-validated canonical
            result through the renderer contract (plan.md §16.1/§16.2,
            chainlink #28): scripts/witness_renderer.py either produces
            an SVG appropriate to the result's kind or raises -- there is
            no third path, no "degraded fallback" branch anywhere in the
            renderer code. Writes NOTHING on failure: no partial SVG, no
            placeholder. renderer_actual is self-reported by the
            renderer function itself, not echoed from the request, and
            cross-checked against the registry key it was dispatched
            under -- an independent observation of what ran, which is
            what makes G20's later declared/actual comparison (#31)
            meaningful. Never mutates a witness spec on disk (a reviewed,
            normative artifact); prints the output block a draft would
            quote.
  validate-witness  G1a/G1b over witness specs (plan.md §16.1, chainlink
            #27) plus G2: the witnessed `query` must resolve to a query
            declared `pure: true` in the concept's own spec, matched the
            way validate_boundary_contracts.py matches a constraint (on
            the spec's own `concept` field, never a filename). Also
            validates the canonical results under ci/results/witnesses/,
            recomputing value_domain and value_hash -- the normative
            determinism artifact `render_hash` deliberately is not.
            Witness coverage (G18, #29), determinism across a
            regeneration (G19, #30) and degeneracy against the declared
            expectation (G20, #31) are separate gates, not this
            validator. A witness is EVIDENCE, never assurance: nothing
            here reaches satisfies(), accepted_evidence_kinds or
            closure_kind.
  gate-g18  Stage 4's witness coverage gate (plan.md §16.2, chainlink
            #29): every query marked `witness_required: true` in a
            concept spec must resolve to a genuinely valid witness spec
            (validate-witness's own G1a/G1b/G2 bar) whose declared
            rendering actually exists on disk. Coverage is relative to
            the DECLARED feature set only -- an undeclared query is
            invisible to this gate, the same boundary R2 draws against
            accepted I. The same `(concept, query)` declared true in more
            than one concept spec, or covered by a genuinely valid
            witness in more than one crate, is ambiguous and excluded
            rather than resolved from whichever sorted first.
  gate-g19  Stage 8A/CI's witness determinism gate (plan.md §16.2,
            chainlink #30): every genuinely valid witness spec's
            declared `determinism.value_hash` must match a FRESH
            regeneration's `value_hash` -- regeneration is unconditional
            and internal to this gate, dispatched to the project
            descriptor's `witness_backend` command every run, passing
            that spec's own current witness_id/concept/query/fixture_id
            /seed/renderer as arguments so a regenerated result's
            identity is constructed from the current spec and checked
            against it before its hash is ever trusted. With no backend
            configured, nothing was actually re-evaluated this run and
            the gate blocks -- an earlier version instead trusted
            whatever canonical result already sat on disk, which an
            external review found let a stale file outlive a producer's
            real behavior change and pass regardless. `render_hash` is
            never read here: a determinism claim is about the measured
            VALUE, not the rendering, and a changed `render_hash` alone
            must never block. Reuses validate_witness.py's own G1a/G1b
            result validation rather than re-hashing anything.
  gate-g20  Stage 4.5's degenerate-witness gate (plan.md §12's gate
            table, chainlink #31): `expectation.value_distribution:
            must-vary` but the current genuinely valid canonical result
            measures only one distinct value, and `coverage_region`
            inconsistent with `fixture_family` workspace-wide (reuses
            validate_witness.py's own check_family_consistency rather
            than reimplementing it). Both WARN as this gate's own
            report: not a hard Stage-4/CI block, since `gate-g20` alone
            is a fresh recomputation with no promotion attached to it;
            it exits with a THIRD, distinct code, mirroring
            gate-r1-g16's own EXIT_DECISION_REQUIRED tier, never
            collapsing into a clean 0 or the same exit code a real
            block uses. The SAME findings are promoted from WARN to
            ERROR at `approve()` time for a witness spec promotion --
            `specs/_witnesses/*.json` is a recognized artifact type
            there (chainlink #31's own promotion wiring), so "warn
            early, block at promotion if unresolved" is one mechanism,
            not two. An ambiguous witness_id (imported from gate-g19's
            own collection) still blocks outright here regardless --
            a structural identity problem, not a degeneracy one.
  generate-feature-ledger  Stage 4.5's feature ledger generator
            (plan.md §16.4, chainlink #34): a GENERATED, READ-ONLY
            projection at ci/results/feature_ledger.json, one entry per
            DECLARED (witness_required: true) feature. Reuses G18/G19/G20
            for real (including G19's own live regeneration dispatch)
            rather than re-deriving their dispositions, so this is a
            fresh recomputation every run, never a cache of a stale one.
            The two-column discipline plan.md §16.4 names is the whole
            reason this exists: `implementation_observed` (a weak
            liveness fact -- the body executed and produced a stable,
            non-degenerate value) and `assurance_status` (the contract
            is established) are never inferred from each other.
            `assurance_status` is currently always `unsupported` -- see
            scripts/generate_feature_ledger.py's own module docstring
            for why no mechanical link between a witnessed query and a
            pipeline obligation exists yet. Refuses to write a
            schema-invalid result; atomic write, same guarantee
            chainlink #28 established for a witness rendering.
  generate-contact-sheet  Stage 4.5's review surface (plan.md §16.3,
            chainlink #32): a GENERATED, READ-ONLY SVG at
            docs/witnesses/_contact_sheet.svg, one panel per DECLARED
            feature, built over a fresh generate-feature-ledger call --
            never a stale ci/results/feature_ledger.json. Fixed banner
            ("∃-witness evidence -- not verification.") plus, per
            panel, the SAME two-axis discipline #34 established: witness
            /implementation/determinism/degeneracy are drawn as colored
            traffic-light badges, while assurance_status and
            closure_kind are drawn in a completely disjoint, never-green
            palette with an explicit text prefix -- a fully green panel
            can never be scanned as "assurance established." Each
            feature's own generated witness SVG is embedded inline as a
            base64 data URI when its witness is present (never a
            relative file link, so the sheet stays one self-contained
            artifact); missing/unavailable renders an explicit dashed
            placeholder without dropping the panel. Never a promotion
            input -- not recognized by approve()'s dispatcher. Refuses
            to build over an ambiguous declaration or a schema-invalid
            ledger; atomic write, chainlink #28's own guarantee.
  validate-gold-set  G1a/G1b over human gold sets (plan.md §5.2's
            independence argument, chainlink #26): schema, naming, and
            the scope/provenance discipline -- every edge's caller must
            be in the curated scope, every derived_from must be a method
            the curator claimed, and no intra-concept edges (which
            gate-r1-g16 correctly treats as internal helpers). The
            anti-circularity guard is in the schema: `derived_from` has
            no value for "read it in the interaction set", because a
            gold set derived from the artifact it audits makes recall
            vacuous.
  measure-gold-set  Precision, recall and OMISSION against a human gold
            set (chainlink #26). Omission -- gold edges no candidate
            source proposed at all -- is the number that makes "R2
            passed, therefore I is complete" unreadable. Every report
            lists all seven of plan.md §5.2's independent candidate
            sources with their real status, because an omission count is
            only interpretable next to how many sources were actually
            consulted (two exist here; five are not built). Not a gate:
            omission is a finding to read; what fails is being unable to
            measure.
  check-bridges  Stage 8A's bridge harness generation (plan.md §8.3,
            chainlink #47): compiles a promoted bridge's typed
            bridge_logic to a harness for the verifier that OWNS its
            cluster (resolved through the closure profile that names the
            work package requiring the bridge, then verifier_policy),
            writes it under ci/harness/, and dispatches it to the
            configured verifier_backends command, recording the verdict.
            The compiler is total-or-rejecting over a closed expression
            fragment -- "compiles to a harness the owning verifier
            checks" is only a definition if what it cannot compile is
            refused with a reason. With no backend configured nothing is
            dispatched and nothing is recorded: a verifier that never ran
            must never produce a pass.
  gate-g9  Stage 8A's G9 ("bridge check fails", plan.md §12): recompiles
            each promoted bridge and checks that the recorded result is
            about THAT bridge -- the harness on disk matches the
            recompilation, the recorded harness hash equals the
            recomputed one, the verifier owns the cluster, the claim
            passed, and no work package's assurance report asserts a
            bridge_record that disagrees with the check. This is the
            machine relation §8.3's temporary "hash-pin the harness and
            report harness-tested" fallback said did not exist.
  validate-closure  Stage 8C's G1a/G1b over closure profiles and
            degradation records (plan.md §4, chainlink #25), plus G17:
            `deductive` is refused for a Kani-owned cluster, and a
            cluster's profile and degradation record must agree about
            which conditions failed -- in both directions, since a stale
            excuse and an undeclared degradation each hide something.
            One documented exception (chainlink #86): a record naming
            generic_callees_type_universal_or_creusot_owned beside a
            `true` declaration is the CG3 tracking record, not a stale
            excuse -- gate-g14, which can see closure evidence, decides
            whether such a record is still needed.
  gate-g14  Stage 8C's release closure (plan.md §8.5): loads every
            required-guarantee dependency, computes the TRANSITIVE
            closure, detects cycles, evaluates satisfies() on every
            requirement in it, and holds every assumption anywhere in
            the closure against the cluster's own entry trust policy --
            §8.5's motivating case is a depth-2 assumption that every
            direct check passes over. A cycle closes only with an
            explicit well-foundedness discharge naming exactly its
            members (CG6). The one condition no artifact can always
            settle (CG3's generic-callee type universality) is
            recomputed from the workspace's own work-package artifacts
            when they determine it -- the closure AND its declared
            `depends_on` dependencies, per obligation, with
            Creusot/Verus deductive evidence and harnesses project-wide
            (chainlink #93) -- and is otherwise a capability gap that
            blocks without a degradation record naming it and carrying
            a tracking issue (chainlink #86). Outcome is per cluster and
            never global: closes / degraded-under-an-accepted-record /
            blocked.

Not yet implemented:
  Stage 5 emission and Stage 6 attachment are still unbuilt. Automatic
  synthesis of a Stage 7 work-package plan from promoted I/O is also not
  implemented: `generate-work-package` (#122/#134) is the supported,
  plan-driven manifest generator and requires an explicit validated plan.
  Stage 8A has C_static extraction/reconciliation (#24), bridge harness
  generation/dispatch (#47), and G9; Stage 8C has validate-closure/G14
  (#25). Stage 8B acceptance (#26) remains open. `doctor` reports these
  remaining capabilities separately from commands that already exist.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import adjudicator  # noqa: E402
import resources  # noqa: E402
import toolchain  # noqa: E402
import verifier_matrix  # noqa: E402
import verifier_pins  # noqa: E402
from schema_cli import SchemaError, export_schema, render_schema, render_schema_list  # noqa: E402
import callsite_decisions  # noqa: E402
import configure_cargo_profile  # noqa: E402
import configure_crate_profile  # noqa: E402
import scope_reduction  # noqa: E402
from scope_reduction import ScopeReductionError  # noqa: E402
from callsite_decisions import CallsiteDecisionError  # noqa: E402
from extract_c_static import ExtractionError  # noqa: E402
from extract_c_static import extract_crate as extract_c_static_crate  # noqa: E402
import scope_analysis  # noqa: E402
from scope_analysis import ScopeError  # noqa: E402
from gate_g14 import gate_workspace as gate_g14_workspace  # noqa: E402
from gate_g18 import gate_workspace as gate_g18_workspace  # noqa: E402
from gate_g18 import report_findings as report_g18_findings  # noqa: E402
from gate_g19 import gate_workspace as gate_g19_workspace  # noqa: E402
from gate_g19 import report_findings as report_g19_findings  # noqa: E402
from gate_g20 import gate_workspace as gate_g20_workspace  # noqa: E402
from gate_g20 import report_findings as report_g20_findings  # noqa: E402
from generate_feature_ledger import GenerationError as FeatureLedgerGenerationError  # noqa: E402
from generate_feature_ledger import write_ledger as write_feature_ledger  # noqa: E402
from generate_contact_sheet import write_contact_sheet  # noqa: E402
from gate_g9 import check_bridges as check_bridges_g9  # noqa: E402
from gate_g9 import gate_workspace as gate_g9_workspace  # noqa: E402
from gate_g9 import report_findings as report_g9_findings  # noqa: E402
from measure_gold_set import measure_workspace as measure_gold_set_workspace  # noqa: E402
from measure_gold_set import report as report_gold_set_measurements  # noqa: E402
from gate_g14 import report_outcomes as report_g14_outcomes  # noqa: E402
from gate_r1_g16 import gate_workspace as gate_r1_g16_workspace  # noqa: E402
from gate_r1_g16 import report_findings as report_r1_g16_findings  # noqa: E402
from generate_promotion_receipt import PromotionReceiptError  # noqa: E402
from generate_promotion_receipt import accept_promotion  # noqa: E402
from generate_promotion_receipt import record_ruling  # noqa: E402
from manifest_input import ManifestInputError  # noqa: E402
from manifest_input import ensure_manifest_path  # noqa: E402
import next_action  # noqa: E402
from project_descriptor import ProjectDescriptorError  # noqa: E402
from project_descriptor import boundary_dir_for as _boundary_dir_for  # noqa: E402
from project_descriptor import boundary_dirs_for_descriptor  # noqa: E402
from project_descriptor import bridge_dir_for as _bridge_dir_for  # noqa: E402
from project_descriptor import crate_directories_by_identifier  # noqa: E402
from project_descriptor import crate_root_scope_diagnostics  # noqa: E402
from project_descriptor import unresolved_manifest_crate_identifiers  # noqa: E402
from project_descriptor import conflict_dir_for as _conflict_dir_for  # noqa: E402
from project_descriptor import evidence_dir_for as _evidence_dir_for  # noqa: E402
from project_descriptor import exemption_dir_for as _exemption_dir_for  # noqa: E402
from project_descriptor import interaction_dir_for as _interaction_dir_for  # noqa: E402
from validate_concept_spec import load_draft_validator as load_concept_spec_draft_validator  # noqa: E402
from validate_concept_spec import load_validator as load_concept_spec_validator  # noqa: E402
from validate_concept_spec import validate_data as validate_concept_spec_data  # noqa: E402
from validate_concept_spec import validate_draft_data as validate_concept_spec_draft_data  # noqa: E402
from draft_templates import STAGES as draft_template_stages  # noqa: E402
from draft_templates import find as draft_template_find  # noqa: E402
from draft_templates import format_registry_help as draft_template_registry_help  # noqa: E402
from draft_templates import unknown_template_error  # noqa: E402
from project_descriptor import load_project_descriptor as _load_project_descriptor  # noqa: E402
from project_descriptor import protocol_debt_dir_for as _protocol_debt_dir_for  # noqa: E402
import review_checkpoint  # noqa: E402
from review_checkpoint import ApprovalRefused  # noqa: E402
from review_checkpoint import DraftNotStaged  # noqa: E402
from review_checkpoint import approve as checkpoint_approve  # noqa: E402
from review_checkpoint import approve_pair as checkpoint_approve_pair  # noqa: E402
from review_checkpoint import draft_path_for  # noqa: E402
from review_checkpoint import stage_draft  # noqa: E402
from validate_boundary_contracts import check_assumption_identity_collisions  # noqa: E402
from validate_boundary_contracts import load_boundaries_by_id  # noqa: E402
from validate_boundary_contracts import load_draft_validator as load_boundary_draft_validator  # noqa: E402
from validate_boundary_contracts import load_validator as load_boundary_validator  # noqa: E402
from validate_boundary_contracts import validate as validate_boundaries  # noqa: E402
from validate_boundary_contracts import validate_data as validate_boundary_data  # noqa: E402
from validate_boundary_contracts import validate_draft_data as validate_boundary_draft_data  # noqa: E402
from validate_boundary_contracts import valid_boundary_edges_from_crate  # noqa: E402
from validate_boundary_contracts import count_discovered as _count_boundaries  # noqa: E402
from validate_bridge import load_draft_validator as load_bridge_draft_validator  # noqa: E402
from validate_bridge import load_validator as load_bridge_validator  # noqa: E402
from validate_bridge import validate_crate as validate_bridge_crate  # noqa: E402
from validate_bridge import validate_data as validate_bridge_data  # noqa: E402
from validate_bridge import validate_draft_data as validate_bridge_draft_data  # noqa: E402
from validate_bridge import count_discovered as _count_bridges  # noqa: E402
from validate_callsites import callsite_report_dir_for as _callsite_report_dir_for  # noqa: E402
from validate_callsites import load_reports as load_callsite_reports  # noqa: E402
from validate_callsites import validate_workspace as validate_callsites_workspace  # noqa: E402
from validate_callsites import count_discovered as _count_callsite_reports  # noqa: E402
from validate_callsites import Finding as CallsiteFinding  # noqa: E402
from validate_closure import closure_dir_for as _closure_dir_for  # noqa: E402
from validate_closure import count_discovered as _count_closure_artifacts  # noqa: E402
from validate_closure import load_validators as load_closure_validators  # noqa: E402
from validate_closure import validate_data as validate_closure_data  # noqa: E402
from validate_closure import validate_draft_data as validate_closure_draft_data  # noqa: E402
from validate_closure import validate_workspace as validate_closure_workspace  # noqa: E402
from validate_gold_set import count_discovered as _count_gold_sets  # noqa: E402
from validate_gold_set import gold_set_dir_for as _gold_set_dir_for  # noqa: E402
from validate_gold_set import validate_workspace as validate_gold_set_workspace  # noqa: E402
from validate_witness import count_discovered as _count_witnesses  # noqa: E402
from validate_witness import count_results as _count_witness_results  # noqa: E402
from validate_witness import load_draft_validator as load_witness_draft_validator  # noqa: E402
from validate_witness import load_validator as load_witness_validator  # noqa: E402
from validate_witness import validate_crate as validate_witness_crate  # noqa: E402
from validate_witness import validate_draft_data as validate_witness_draft_data  # noqa: E402
from validate_witness import validate_results as validate_witness_results  # noqa: E402
from validate_witness import witness_dir_for as _witness_dir_for  # noqa: E402
import write_authorization  # noqa: E402
import acceptance_policy  # noqa: E402
from acceptance_policy import AcceptanceError  # noqa: E402
from atomic_write import write_atomically  # noqa: E402
import generate_work_package  # noqa: E402
from write_authorization import WriteAuthorizationError  # noqa: E402
from scaffold_crate import ScaffoldError  # noqa: E402
from gate_g20 import validate_witness_for_approval  # noqa: E402
from generate_witness import GenerationError  # noqa: E402
from generate_witness import generate as generate_witness  # noqa: E402
from validate_conflict_resolution import load_draft_validator as load_conflict_resolution_draft_validator  # noqa: E402
from validate_conflict_resolution import load_validator as load_conflict_resolution_validator  # noqa: E402
from validate_conflict_resolution import validate_data as validate_conflict_resolution_data  # noqa: E402
from validate_conflict_resolution import validate_draft_data as validate_conflict_resolution_draft_data  # noqa: E402
from validate_conflict_resolution import validate_workspace as validate_conflict_resolution_workspace  # noqa: E402
from validate_conflict_resolution import count_discovered as _count_conflicts  # noqa: E402
from validate_evidence import load_validator as load_evidence_validator  # noqa: E402
from validate_evidence import valid_evidence_ids  # noqa: E402
from validate_evidence import validate_data as validate_evidence_data  # noqa: E402
from validate_evidence import validate_workspace as validate_evidence_workspace  # noqa: E402
from validate_evidence import count_discovered as _count_evidence  # noqa: E402
from promote_evidence import EvidencePromotionError, promote_evidence  # noqa: E402
from record_assurance import LEDGER_COLLISION_NOTE  # noqa: E402
from record_assurance import RecordAssuranceError  # noqa: E402
from record_assurance import record_assurance  # noqa: E402
from validate_exemption import load_draft_validator as load_exemption_draft_validator  # noqa: E402
from validate_exemption import load_validator as load_exemption_validator  # noqa: E402
from validate_exemption import validate_crate as validate_exemption_crate  # noqa: E402
from validate_exemption import validate_data as validate_exemption_data  # noqa: E402
from validate_exemption import validate_draft_data as validate_exemption_draft_data  # noqa: E402
from validate_exemption import valid_exemption_interaction_ids_from_crate  # noqa: E402
from validate_exemption import count_discovered as _count_exemptions  # noqa: E402
from validate_interaction import load_draft_validator as load_interaction_draft_validator  # noqa: E402
from validate_interaction import load_interactions_by_id  # noqa: E402
from validate_interaction import load_validator as load_interaction_validator  # noqa: E402
from validate_interaction import validate_crate as validate_interaction_crate  # noqa: E402
from validate_interaction import validate_data as validate_interaction_data  # noqa: E402
from validate_interaction import validate_draft_data as validate_interaction_draft_data  # noqa: E402
from validate_interaction import count_discovered as _count_interactions  # noqa: E402
from validate_promotion_receipt import load_validator as load_promotion_validator  # noqa: E402
from validate_protocol_debt import load_draft_validator as load_protocol_debt_draft_validator  # noqa: E402
from validate_protocol_debt import load_validator as load_protocol_debt_validator  # noqa: E402
from validate_protocol_debt import valid_interaction_ids_from_crate  # noqa: E402
from validate_protocol_debt import validate_crate as validate_protocol_debt_crate  # noqa: E402
from validate_protocol_debt import validate_data as validate_protocol_debt_data  # noqa: E402
from validate_protocol_debt import validate_draft_data as validate_protocol_debt_draft_data  # noqa: E402
from validate_protocol_debt import count_discovered as _count_protocol_debt  # noqa: E402
from validate_promotion_receipt import validate_file as validate_promotion_file  # noqa: E402
from validate_work_package import load_validator as load_work_package_validator  # noqa: E402
from validate_work_package import validate_file as validate_work_package_file  # noqa: E402
from scan_summary import pass_line  # noqa: E402
import verifier_run  # noqa: E402
import verifier_run_export  # noqa: E402
from select_pilot_cluster import exit_code_for as _pilot_exit_code_for  # noqa: E402
from select_pilot_cluster import render_report as _render_pilot_report  # noqa: E402
from select_pilot_cluster import select_pilot  # noqa: E402
from project_state import build_consolidated_check  # noqa: E402
from project_state import build_project_state  # noqa: E402
from project_state import canonical_json  # noqa: E402
from project_state import render_check_text  # noqa: E402
from project_state import render_next_action_text  # noqa: E402
from project_state import render_status_text  # noqa: E402
from project_state import _rel  # noqa: E402
import write_set  # noqa: E402
import scaffold_crate  # noqa: E402
from ligature_install import MANIFEST_RELATIVE_PATH  # noqa: E402
from ligature_install import InstallError  # noqa: E402
from ligature_install import accept_policy  # noqa: E402
from ligature_install import accept_fixture_value as accept_descriptor_fixture_value  # noqa: E402
from ligature_install import default_project_name  # noqa: E402
from ligature_install import inspect_adjudicator_pin  # noqa: E402
from ligature_install import init_workspace  # noqa: E402
from ligature_install import inspect as inspect_installation  # noqa: E402
from ligature_install import migrate as migrate_installation  # noqa: E402
from ligature_install import render_report_text as render_installation_report  # noqa: E402
from assumption_registry import RegistryError  # noqa: E402
from assumption_registry import check_assumption_registry  # noqa: E402
from assumption_registry import migrate_assumption_refs  # noqa: E402
from assumption_registry import render_migration_text  # noqa: E402

ROOT = resources.resource_root()
PROMPTS = ROOT / "prompts"

WORK_PACKAGE_GENERATION_CAPABILITY = (
    "plan-driven Stage 7 manifest generation from an explicit validated plan; "
    "it does not infer package scope or synthesize plans from promoted I/O"
)

NOT_YET_IMPLEMENTED = {
    "G4/G5 evidence tracing/grounding": "implemented for interaction-level traceability -- G4 rejects "
    "evidence_links that do not resolve to valid workspace evidence during validation, approval, and "
    "promotion acceptance; G5 "
    "warns on ungrounded reliances during drafting/validation and blocks them at promotion acceptance. "
    "Because evidence_links are interaction-scoped, one valid link grounds that interaction's reliances "
    "collectively; semantic evidence-to-obligation matching remains a human review",
    "emission": "M3's I-schema is now complete (#16-#20); emission (Stage 5) itself is still not built",
    "attach": "M3's I-schema is now complete (#16-#20); attach (Stage 6) itself is still not built",
    "automatic promoted-I/O synthesis": "not implemented: there is no generator that infers a Stage 7 plan "
    f"from promoted I/O. The supported command provides {WORK_PACKAGE_GENERATION_CAPABILITY} (#122/#134)",
    "8A": "partly implemented -- C_static extraction and R1/G16 are real (#24), bridge harness "
    "generation, verifier dispatch and G9 are real (#47: check-bridges, gate-g9), and per-obligation "
    "assurance records have a record schema (#23) plus the report container G14 reads (#25). What is "
    "missing is the runner that emits a work package's OBLIGATION records from a real verifier run; "
    "bridge records now have one (ci/results/bridge_checks/), and no verifier backend is configured "
    "in this repository, so nothing here dispatches for real",
    "8B": "#26 (M4)",
}

_TEMPLATE_VAR = re.compile(r"\{\{(\w+)\}\}")


class PipelineError(Exception):
    """A fail-closed CLI refusal, optionally carrying the shared
    structured `next_action` that names the absent input, who supplies it,
    and the exact command (scripts/next_action.py, chainlink #235/#237)."""

    def __init__(self, message: str, next_action: dict | None = None):
        super().__init__(message)
        self.next_action = next_action


def load_project_descriptor(path: Path, workspace: Path | None = None) -> dict:
    """Thin wrapper: the real logic lives in project_descriptor.py, shared
    with validate_work_package.py (which can't import this module back --
    pipeline.py already imports from validate_work_package.py, so the
    reverse would be circular). Re-raises as PipelineError so main()'s
    existing exception handling doesn't need to know about a second
    exception type. When a workspace is supplied, also enforce the
    workspace-relative crate-root boundary before a command follows one
    (date-ligature-009)."""
    try:
        descriptor = _load_project_descriptor(path)
    except ProjectDescriptorError as e:
        raise PipelineError(str(e))
    if workspace is not None:
        diagnostics = crate_root_scope_diagnostics(workspace, descriptor)
        if diagnostics:
            raise PipelineError(
                "project descriptor has crate-root paths outside the workspace:\n"
                + "\n".join(f"  - {line}" for line in diagnostics)
            )
    return descriptor


def render_prompt(template_path: Path, variables: dict[str, str]) -> str:
    """{{var}} substitution -- deliberately not str.format(), since the
    templates embed literal JSON with single braces."""
    text = template_path.read_text()

    def _sub(match: re.Match) -> str:
        key = match.group(1)
        if key not in variables:
            raise PipelineError(f"template {template_path} references undefined variable {{{{{key}}}}}")
        return variables[key]

    rendered = _TEMPLATE_VAR.sub(_sub, text)

    # A malformed placeholder (e.g. containing a paren or space) won't
    # match _TEMPLATE_VAR's \w+ and would otherwise pass through silently
    # instead of raising -- catch that class of template-authoring bug
    # here rather than shipping a prompt with a literal {{...}} in it.
    leftover = re.search(r"\{\{[^}]*\}\}", rendered)
    if leftover:
        raise PipelineError(
            f"template {template_path} has an unresolved placeholder "
            f"{leftover.group(0)!r} that didn't match \\w+ -- fix the "
            "template, don't add ad hoc syntax to render_prompt"
        )

    return rendered


def invoke_llm_backend(backend: dict, prompt: str, runner=subprocess.run) -> str:
    """Pluggable one-shot backend (plan.md §6.1). Prompt is always piped
    via stdin regardless of backend, to avoid fighting each tool's own
    argument-length/quoting conventions for a long structured prompt.
    `runner` is injectable for testing -- never actually shells out in a
    unit test."""
    kind = backend["kind"]
    if kind == "manual":
        raise PipelineError(
            "llm_backend.kind is 'manual' -- print the prompt yourself and "
            "call stage_draft() with the result; invoke_llm_backend() does "
            "not run anything for manual mode."
        )

    default_commands = {
        "claude": ["claude", "-p"],
        "codex": ["codex", "exec"],
        "opencode": ["opencode", "run"],
    }
    if kind not in default_commands:
        raise PipelineError(f"unknown llm_backend.kind {kind!r}")

    command = backend.get("command")
    argv = command.split() if command else default_commands[kind]

    result = runner(argv, input=prompt, capture_output=True, text=True)
    if result.returncode != 0:
        raise PipelineError(
            f"LLM backend {argv} exited {result.returncode}: {result.stderr}"
        )
    return result.stdout


def parse_llm_json_output(raw: str) -> dict:
    """The templates require JSON-only output. Tolerates exactly one
    deviation: the *entire* response wrapped in a single markdown fence
    (```json ... ``` with nothing else before or after) -- the single most
    common way models violate "JSON only" while still being unambiguous
    about what to extract. Anything looser (prose before/after the fence,
    multiple fences) is deliberately NOT unwrapped and hard-fails instead --
    review finding D8: an earlier version of this docstring over-claimed
    tolerance here. That failure is acceptable-by-design (retry/escalate,
    plan.md §16.1's "no partial output if you are unsure" principle), not a
    bug to paper over by guessing which fenced block was the real answer."""
    text = raw.strip()
    fence = re.match(r"^```(?:json)?\s*\n(.*)\n```$", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise PipelineError(
            f"LLM backend output was not valid JSON (after fence-stripping): {e}\n"
            f"raw output was:\n{raw}"
        )


def cmd_validate(args: argparse.Namespace) -> int:
    descriptor = load_project_descriptor(args.descriptor, args.workspace)
    findings_total = []
    discovered = 0
    valid_boundaries: list[dict] = []
    for crate in descriptor["crates"]:
        crate_root = args.workspace / crate["crate_dir"]
        specs_search_root = args.workspace / crate["specs_search_root"]
        try:
            findings_total.extend(validate_boundaries(crate_root, specs_search_root, args.workspace))
            discovered += _count_boundaries(crate_root)
        except FileNotFoundError as e:
            # A crate_dir typo in the descriptor must be a loud failure,
            # not a silent "0 boundaries found, all clean" (external
            # review finding, high severity).
            raise PipelineError(f"crate {crate['crate_dir']!r} in the project descriptor: {e}")
        valid_boundaries.extend(
            load_boundaries_by_id(
                _boundary_dir_for(crate, args.workspace), specs_search_root, args.workspace
            ).values()
        )

    # chainlink #6: composite assumption identity (boundary_id/tracking_issue/
    # assumption_hash) is workspace-wide, but G1b's own tracking-issue-
    # uniqueness check is scoped to one boundary file -- this is the
    # cross-crate half, over every genuinely valid boundary discovered above.
    findings_total.extend(check_assumption_identity_collisions(valid_boundaries))

    # chainlink #59: the canonical assumption registry gate (G21) -- missing,
    # ambiguous, hash-disagreeing, dangling references; legacy composites get
    # a non-blocking deprecation once a registry exists. No registry present
    # is phase A's old-workspace-only state and adds nothing.
    findings_total.extend(check_assumption_registry(args.workspace, boundaries=valid_boundaries))

    errors = [f for f in findings_total if f.severity == "error"]
    infos = [f for f in findings_total if f.severity == "info"]

    if infos:
        print(f"INFO: {len(infos)} non-blocking finding(s)")
        for f in infos:
            print(f"  - {f}")

    if not errors:
        print(pass_line(discovered, "boundary contracts", "G1a/G1b/G2+", args.workspace))
        return 0

    print(f"FAIL: {len(errors)} finding(s)")
    for f in errors:
        print(f"  - {f}")
    return 1


def cmd_validate_work_package(args: argparse.Namespace) -> int:
    # The positional argument is checked before anything else (chainlink
    # #83): a missing path or a directory must name the argument the user
    # got wrong -- `error: manifest not found: <path>`, exit 1 -- not
    # traceback out of pathlib, and not report whatever else the
    # workspace happens to lack (a descriptor, a schema) first. A missing
    # manifest is also a Stage 7 producer gap, so the refusal names the
    # plan -> authorize-write -> generate-work-package route (chainlink
    # #236).
    try:
        ensure_manifest_path(args.manifest, "manifest")
    except ManifestInputError as e:
        if not args.manifest.exists() and not args.manifest.is_dir():
            print(f"error: {e}", file=sys.stderr)
            _print_next_action(
                next_action.work_package_manifest_next_action(
                    work_package=args.manifest.stem or None,
                    manifest_path=str(args.manifest),
                )
            )
            return 1
        raise

    # Default to the workspace root, never None -- omitting --specs-search-root
    # must not silently disable assumption-ref resolution (external review,
    # high severity: a real manifest with trusted_assumptions printed OK
    # via this exact code path without the check ever running).
    specs_search_root = args.specs_search_root if args.specs_search_root is not None else args.workspace

    # Restrict trusted-assumption resolution to the project descriptor's
    # own declared <crate_dir>/specs/_boundaries directories -- otherwise
    # a schema-shaped JSON file dropped anywhere under a directory named
    # _boundaries counts as "a real boundary contract" (external review:
    # reproduced with junk/not-a-crate/_boundaries/anything.json).
    try:
        descriptor = load_project_descriptor(args.descriptor, args.workspace)
    except OSError as e:
        # Same defect class, same command (chainlink #83): an absent
        # default descriptor used to escape as a FileNotFoundError
        # traceback instead of naming the file it wanted.
        raise PipelineError(f"cannot read project descriptor {args.descriptor}: {e}")
    allowed_boundary_dirs = boundary_dirs_for_descriptor(descriptor, args.workspace)

    validator = load_work_package_validator()
    findings = validate_work_package_file(
        args.manifest, validator, args.workspace, specs_search_root, allowed_boundary_dirs, descriptor
    )
    errors = [f for f in findings if f.severity == "error"]
    infos = [f for f in findings if f.severity == "info"]

    if infos:
        print(f"INFO: {len(infos)} non-blocking finding(s)")
        for f in infos:
            print(f"  - {f}")

    if not errors:
        print("OK: work package manifest passes G1a and §10.1 checks")
        return 0

    print(f"FAIL: {len(errors)} finding(s)")
    for f in errors:
        print(f"  - {f}")
    return 1


def cmd_validate_promotion(args: argparse.Namespace) -> int:
    # Checked first, for the same reason cmd_validate_work_package checks
    # its manifest first (chainlink #83): the receipt argument is the
    # thing the user controls directly, so a missing path or a directory
    # reports `error: receipt not found: <path>` (exit 1) rather than a
    # traceback or an unrelated workspace problem.
    ensure_manifest_path(args.receipt, "receipt")

    # Optional, not required: most receipts have no witnesses at all,
    # and this fixture-level workspace may have no project descriptor
    # (chainlink #35). Loaded only when it genuinely exists, so a
    # witness-free workspace's behavior is unchanged; when it DOES
    # exist, canonical crate-scoped witness specs in artifact_manifest
    # are recognized and hashed with the witness promotion-digest
    # instead of a plain byte hash (plan.md §16.5).
    descriptor = load_project_descriptor(args.descriptor, args.workspace) if args.descriptor.is_file() else None
    validator = load_promotion_validator()
    findings = validate_promotion_file(args.receipt, validator, args.workspace, descriptor)

    if not findings:
        print("OK: promotion receipt passes G1a and §7.1 checks")
        return 0

    print(f"FAIL: {len(findings)} finding(s)")
    for f in findings:
        print(f"  - {f}")
    return 1


def cmd_accept_promotion(args: argparse.Namespace) -> int:
    try:
        target_path = accept_promotion(
            workspace_root=args.workspace,
            cluster=args.cluster,
            reviewer=args.reviewer,
            policy_path=args.policy_path,
            artifact_paths=args.artifact,
            descriptor_path=args.descriptor,
            accepted_at=args.accepted_at,
        )
    except (PromotionReceiptError, ApprovalRefused, ValueError, ProjectDescriptorError) as e:
        raise PipelineError(str(e))
    print(f"accepted: {target_path}")
    return 0


def cmd_record_ruling(args: argparse.Namespace) -> int:
    """`ligature record-ruling --reviewer <name> --verdict ratified|rejected
    --artifact <path> [--artifact <path> ...] [--ruled-at <YYYY-MM-DD>]`
    (docs/cli-contract.md §1, §10): the explicit human event Stage 4.5 is
    gated on (chainlink #82). Writes nothing but its own append-only
    entry in `ci/results/human_rulings.jsonl`.

    Exit codes: 0 recorded; 1 refused (empty `--reviewer`, a verdict
    outside `ratified|rejected`, a malformed `--ruled-at`, an artifact
    path that cannot be hashed into a manifest -- missing, escaping the
    workspace, an alias of another entry, a generated review projection --
    or a missing/invalid project descriptor, since the descriptor's
    crates are what anchor the same manifest computation
    accept-promotion will compare against)."""
    try:
        entry = record_ruling(
            workspace_root=args.workspace,
            artifact_paths=args.artifact,
            reviewer=args.reviewer,
            verdict=args.verdict,
            descriptor_path=args.descriptor,
            ruled_at=args.ruled_at,
            issuer_kind=args.issuer_kind,
        )
    except (PromotionReceiptError, ValueError, ProjectDescriptorError) as e:
        raise PipelineError(str(e))
    print(f"recorded ruling: {entry['verdict']} over {len(entry['artifacts'])} artifact(s)")
    print(f"reviewer: {entry['reviewer']} at {entry['ruled_at']}")
    print(f"log: {args.workspace / 'ci' / 'results' / 'human_rulings.jsonl'}")
    return 0


def cmd_accept_policy(args: argparse.Namespace) -> int:
    """`ligature accept-policy --reviewer <name> [--policy-path <path>]
    [--version <name>@<major>.<minor>]` (docs/cli-contract.md §1, §8):
    record a reviewed governance change to a normative user-owned
    document -- the reliance policy -- as the manifest's reviewed
    `base_hash`, so the edit stops reading as drift (chainlink #78). The
    explicit accept path analogous to `accept-promotion`: the recorded base
    moves through this command and nothing else, which is what makes the
    drift signal trustworthy.

    `--policy-path` defaults to the descriptor's
    `compatibility_policy.reliance_policy_path`; an explicit path that
    disagrees with the declaration is refused. The document must carry
    exactly one `Policy version: <name>@<major>.<minor>` marker line, the
    same convention `accept-promotion` reads.

    `--version` (chainlink #113) is how a human reaches that state from the
    template `init` ships, whose marker line is still a placeholder: one
    command stamps the marker line -- that line and nothing else in the
    document -- and records the result as reviewed, so Stage 4.5 is
    reachable without hand-editing a document every project declares a
    `protected_root`. It is equally the way to bump a real version on a
    substantive policy change. A human checkpoint, like `approve` and
    `accept-promotion`: never run it on a human's behalf. Without it,
    nothing is written but the manifest.

    Exit codes per docs/exit-code-contract.md: 0 recorded; 2 refused
    (uninitialized workspace, unresolvable/disagreeing path, missing or
    malformed document, malformed `--version`, empty reviewer)."""
    try:
        result = accept_policy(
            workspace=args.workspace,
            reviewer=args.reviewer,
            policy_path=args.policy_path,
            version=args.version,
        )
    except InstallError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"accepted policy: {result['path']}")
    print(f"reviewer: {result['reviewer']}")
    if result["stamped"]:
        previous = result["previous_version"] or "the shipped placeholder"
        print(f"stamped: Policy version: `{result['policy_version']}` (was {previous})")
    print(f"policy version: {result['policy_version']}")
    print(f"previous hash: {result['previous_hash']}")
    print(f"accepted hash: {result['accepted_hash']}")
    return 0


def cmd_reduce_scope(args: argparse.Namespace) -> int:
    """`ligature reduce-scope --cluster <name> --work-package <WP>
    --function <path>|--obligation <id> [--function ...|--obligation ...]
    --reason <text> --capability-gap <text> --evidence <path>
    --verifier creusot|kani|verus --tool-version <version> --reviewer
    <name>` (chainlink #232/#238): record an explicit unverifiable region
    in the append-only `ci/results/scope_reductions.jsonl` ledger.

    The named functions/obligations must be declared by the canonical
    `ci/manifest/<work_package>.json`, and the evidence path must be
    workspace-relative, exist, and be pinned by SHA-256. Writes only the
    ledger -- never a manifest. A human checkpoint like `record-ruling`
    and `accept-policy`: never run it on a human's behalf.

    Exit codes per docs/exit-code-contract.md: 0 recorded; 2 refused
    (invalid names, unknown region, missing/escaping evidence, an
    unreadable chain, or empty reviewer)."""
    try:
        entry = scope_reduction.reduce_scope(
            workspace_root=args.workspace,
            cluster=args.cluster,
            work_package=args.work_package,
            functions=args.function,
            obligation_ids=args.obligation,
            reason=args.reason,
            capability_gap=args.capability_gap,
            evidence_path=args.evidence,
            verifier=args.verifier,
            tool_version=args.tool_version,
            reviewer=args.reviewer,
        )
    except (ScopeReductionError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"recorded scope reduction: {entry['reduction_id']}")
    print(f"cluster: {entry['cluster']} / work package: {entry['work_package']}")
    print(
        f"region: {len(entry['functions'])} function(s), "
        f"{len(entry['obligation_ids'])} obligation id(s)"
    )
    print(f"verifier: {entry['verifier']} {entry['tool_version']} (gap: {entry['capability_gap']})")
    print(f"reviewer: {entry['reviewer']} at {entry['timestamp']}")
    print(f"ledger: {scope_reduction.ledger_path(args.workspace)}")
    return 0


def cmd_restore_scope(args: argparse.Namespace) -> int:
    """`ligature restore-scope --reduction-id <id> --evidence <path>
    --tool-version <version> --reviewer <name>` (chainlink #232/#238):
    record a reviewed widening of a previously reduced region.

    Upgrade-only: `--tool-version` must be strictly newer than the
    reduction's pinned version. Refuses an unknown id, an id naming a
    restore entry, an already-restored reduction, a reduction whose
    recorded evidence no longer hashes to its pinned value, or an equal
    or older version. The region is copied from the reduction, so a
    restore cannot widen a different set. Writes only the ledger.

    Exit codes per docs/exit-code-contract.md: 0 recorded; 2 refused."""
    try:
        entry = scope_reduction.restore_scope(
            workspace_root=args.workspace,
            reduction_id=args.reduction_id,
            evidence_path=args.evidence,
            tool_version=args.tool_version,
            reviewer=args.reviewer,
        )
    except (ScopeReductionError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"recorded scope restoration: {entry['reduction_id']} (restores {entry['restores']})")
    print(f"cluster: {entry['cluster']} / work package: {entry['work_package']}")
    print(
        f"region: {len(entry['functions'])} function(s), "
        f"{len(entry['obligation_ids'])} obligation id(s)"
    )
    print(f"verifier: {entry['verifier']} {entry['tool_version']}")
    print(f"reviewer: {entry['reviewer']} at {entry['timestamp']}")
    print(f"ledger: {scope_reduction.ledger_path(args.workspace)}")
    return 0


def cmd_accept_fixture_value(args: argparse.Namespace) -> int:
    """`ligature accept-fixture-value --path FIELD --reviewer NAME`:
    record an explicit decision to retain a legitimate shipped descriptor
    value. The value hash is checked by P0, so changing the field invalidates
    the acceptance. This is a human checkpoint and is never implicit in
    `init`."""
    try:
        record = accept_descriptor_fixture_value(
            args.workspace,
            args.descriptor,
            args.path,
            args.reviewer,
            args.accepted_at,
        )
    except InstallError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"accepted fixture value: {record['path']}")
    print(f"reviewer: {record['reviewer']} at {record['accepted_at']}")
    print(f"value hash: {record['value_sha256']}")
    return 0


def cmd_authorize_write(args: argparse.Namespace) -> int:
    """`ligature authorize-write --issue N --path P --op K --issuer <name>
    [--issuer-kind human|supervisor] [--ttl S] [--one-shot] [--note T]
    [--issued-at T] [--json]` (docs/cli-contract.md §1, §10): record one
    issue-scoped capability authorizing a single sanctioned write into a
    declared `protected_roots` path (chainlink #114), so a protected write
    that is genuinely required no longer needs `allowed_roots` widened (which
    deletes the boundary) or a hand-edit outside every tool (which the audit
    trail cannot tell apart from an intrusion).

    Writes exactly one append-only record to
    `ci/results/protected-writes.jsonl` -- the grant itself, with the fields
    its authority is of: the exact path or bounded pattern, the operation,
    the issue, `issued_at`/`expires_at`, the one-shot flag, the issuer, the
    grant id, and audit metadata. `write-set-check` reports grants active for
    that issue; authorized generators consume only the exact operation and
    path they implement. Other ledger event kinds are ignored as authority.

    A human checkpoint in the `human` lane (`--issuer-kind human`, the
    default) on the same terms as `approve`/`accept-policy`/
    `record-ruling`: never run it on a human's behalf. The `supervisor` lane
    is the automation one, and it is only reachable for an identity the
    descriptor explicitly whitelists in
    `write_set.authorized_supervisors` -- a named machine-checkable list,
    re-verified by the consumer every time it honors a record, never an
    unbounded LLM prose permission. `--note` is recorded and never read back
    as authority, with one narrow exception: a verifier-agent grant's note
    must cite the `--verification` record it relies on (chainlink #286),
    because the reader honors the grant only for the record it names.

    Exit codes per docs/exit-code-contract.md: 0 recorded; 2 refused --
    every refusal is about the request (no valid descriptor, an unbound or
    vacuous path, a path no `protected_roots` pattern covers or one
    `allowed_roots` already permits, an undeclared supervisor, a TTL outside
    its bounds, `--one-shot` on a pattern, a replayed grant, or a ledger
    inside a protected root), and a refusal writes nothing."""
    try:
        verification_record = None
        if getattr(args, "verification", None) is not None:
            verification_path = Path(args.verification)
            if not verification_path.is_absolute():
                verification_path = args.workspace / verification_path
            verification_record = acceptance_policy.read_verification_record(verification_path)
        grant = write_authorization.authorize_write(
            args.workspace,
            issue=args.issue,
            path=args.path,
            op=args.op,
            issuer=args.issuer,
            issuer_kind=args.issuer_kind,
            ttl_seconds=args.ttl,
            one_shot=args.one_shot,
            note=args.note,
            issued_at=args.issued_at,
            descriptor_path=args.descriptor,
            verification_record=verification_record,
        )
    except (WriteAuthorizationError, ProjectDescriptorError, AcceptanceError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if args.json:
        print(canonical_json(grant.as_record()))
        return 0
    print(f"grant: {grant.grant_id}")
    print(f"issue: {grant.issue}")
    print(f"path: {grant.path} ({grant.path_kind})")
    print(f"op: {grant.op}")
    if grant.one_shot:
        # Said at the moment the grant is recorded, which is the only moment a
        # reader can act on it: `spent` is an attribution the check reports, not
        # a counter it keeps, so the operator issuing the grant is the one who
        # has to know that a further sanctioned write needs a further record.
        print(
            "one_shot: yes -- one exact file rather than a standing grant. write-set-check reports "
            "the write it authorizes as `spent`, which is an attribution and not a count: a "
            "workspace snapshot counts no edits to that file, so what bounds this grant is its "
            "TTL. Issue a further grant for further sanctioned writes"
        )
    else:
        print("one_shot: no")
    print(f"issuer: {grant.issuer} ({grant.issuer_kind})")
    print(f"issued at: {grant.issued_at}")
    print(f"expires at: {grant.expires_at} (ttl {grant.ttl_seconds}s)")
    print(f"ledger: {write_authorization.GRANT_LEDGER_REL} (line {grant.line})")
    print(
        f"check it with: write-set-check --issue {grant.issue} "
        "(this grant authorizes nothing outside its own issue, path, operation and TTL)"
    )
    return 0


def cmd_scaffold_crate(args: argparse.Namespace) -> int:
    """`ligature scaffold-crate --issue N --crate <name> [--grant-id GW-...]
    [--json]` (docs/cli-contract.md §1, §8): write a missing crate's
    `Cargo.toml` and its canonical `src/lib.rs`, deterministically, from the
    project descriptor alone (chainlink #115).

    A port-mode pilot whose declared crate does not exist yet has no manifest,
    so every downstream command in the chain has nothing to read. #114 made
    that write *authorizable*; this verb makes it *generatable*, which is the
    other half: the fallback was a human hand-writing a protected-root file
    under `authorize-write`, which stalls the worker and produces a manifest
    nobody can reproduce.

    **It writes at most two files, and they are not the same kind of write.**
    The manifest is a protected-root write and requires an active issue-scoped
    `write` grant at exactly that path, read through the same
    `write_authorization` reader `write-set-check` consumes -- so this command
    cannot believe a grant is live when the conformance check would report it
    expired. The `src/lib.rs` skeleton is inside `allowed_roots`, needs no
    grant, and is never overwritten once it exists: `<crate>/src/` belongs to
    the implementing agent. That asymmetry is the acceptance criterion, made
    literal -- a missing-crate pilot bootstraps without anyone being granted
    raw `Cargo.toml` write scope, because the one protected write it does need
    is bounded to one file, one operation, one issue and one expiry.

    **There is no flag for manifest content.** Both files are pure functions
    of the descriptor's declared crate entry plus two module constants; the
    command accepts no text, no extra file, and no path of its own. It writes
    no implementation code and no normative policy or spec content, and it
    refuses a target that lands in a canonical pipeline artifact location, a
    declared crate's `specs/` tree, or the pinned upstream checkout.

    **Idempotent, or it fails clearly.** A manifest already holding exactly
    the rendered bytes is reported `unchanged` and nothing is written. A
    manifest already holding different bytes is refused, never overwritten --
    a manifest is a build input somebody may depend on. An existing
    `src/lib.rs` is `preserved` with its hashes.

    Before reporting success it re-derives every claim and records each as a
    named check in the receipt: the descriptor is still schema-valid (via
    `doctor`'s own gate), the manifest parses as TOML and holds exactly the
    rendered bytes, the skeleton exists and is non-empty, `write_set`'s own
    `check_write_set` reports the write just made in `authorized_writes` under
    *this* grant id, and `ligature_install.inspect()`'s installation verdict
    is recorded. That last one is recorded rather than enforced beyond its
    descriptor gate, because this command touches none of the files
    `migrate`/`accept-policy` own.

    Exit codes per docs/exit-code-contract.md: 0 scaffolded (or already
    exactly so); 1 a blocking post-write check failed (the files are on disk
    and the receipt names the check, because at that point the honest report
    is the one that says so); 2 refused -- every refusal is about the request,
    and a refusal writes nothing at all."""
    try:
        report = scaffold_crate.scaffold_crate(
            args.workspace,
            issue=args.issue,
            crate=args.crate,
            grant_id=args.grant_id,
            descriptor_path=args.descriptor,
        )
    except (
        ScaffoldError,
        WriteAuthorizationError,
        ProjectDescriptorError,
        InstallError,
    ) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if args.json:
        print(canonical_json(report.as_dict()))
    else:
        print(scaffold_crate.render_report_text(report))
    return 1 if report.state == scaffold_crate.CHECK_FAILED else 0


def cmd_configure_cargo_profile(args: argparse.Namespace) -> int:
    """Merge typed Cargo profile settings into the root Cargo.toml."""
    changes = {
        "inherits": args.inherits,
        "opt-level": args.opt_level,
        "debug": args.debug,
        "split-debuginfo": args.split_debuginfo,
        "strip": args.strip,
        "debug-assertions": args.debug_assertions,
        "overflow-checks": args.overflow_checks,
        "lto": args.lto,
        "panic": args.panic,
        "incremental": args.incremental,
        "codegen-units": args.codegen_units,
        "rpath": args.rpath,
    }
    changes = {key: value for key, value in changes.items() if value is not None}
    try:
        record = configure_cargo_profile.configure_profile(
            args.workspace,
            issue=args.issue,
            profile=args.profile,
            changes=changes,
            descriptor_path=args.descriptor,
            grant_id=args.grant_id,
        )
    except configure_cargo_profile.ProfileConfigurationError as error:
        if args.json:
            print(canonical_json(configure_cargo_profile.error_document(error)))
        else:
            print(f"error: {error}", file=sys.stderr)
        return 2
    if args.json:
        print(canonical_json(record))
    else:
        print(configure_cargo_profile.render_text(record))
    return 0


def cmd_configure_crate(args: argparse.Namespace) -> int:
    """Apply one declared typed Cargo profile to an existing crate manifest."""
    try:
        record, diff = configure_crate_profile.configure_crate_profile(
            args.workspace,
            issue=args.issue,
            crate=args.crate,
            profile=args.profile,
            descriptor_path=args.descriptor,
            grant_id=args.grant_id,
            creusot_std_path=args.creusot_std_path,
        )
    except configure_crate_profile.CrateProfileError as error:
        if args.json:
            print(canonical_json(configure_crate_profile.error_document(error)))
        else:
            print(f"error: {error}", file=sys.stderr)
        return 2
    if args.json:
        if diff:
            print(diff, file=sys.stderr, end="")
        print(canonical_json(record))
    else:
        print(configure_crate_profile.render_text(record, diff))
    return 0


def _print_next_action(action: dict | None) -> None:
    """Print the shared structured guidance after a text refusal."""
    if action is not None:
        sys.stderr.write(next_action.render_next_action_text(action))


def cmd_generate_work_package(args: argparse.Namespace) -> int:
    """Stage 7: derive and authorize one canonical work-package manifest."""
    missing = [
        flag for flag, value in (
            ("--plan", args.plan), ("--issue", args.issue),
            ("--toolchain", args.toolchain), ("--target", args.target),
        ) if value is None
    ]
    if missing:
        error = generate_work_package.GenerationError(
            "missing-input", "required inputs are missing: " + ", ".join(missing), missing
        )
        if args.json:
            print(canonical_json(generate_work_package.error_document(error)))
        else:
            print(f"error: {error}", file=sys.stderr)
        return 2
    try:
        result = generate_work_package.generate(
            workspace=args.workspace,
            descriptor_path=args.descriptor,
            plan_path=args.plan,
            issue=args.issue,
            toolchain=args.toolchain,
            target=args.target,
            features=args.feature,
            grant_id=args.grant_id,
            regenerate=args.regenerate,
            adopt_existing=args.adopt_existing,
        )
    except generate_work_package.GenerationError as error:
        if args.json:
            print(canonical_json(generate_work_package.error_document(error)))
        else:
            print(f"error: {error}", file=sys.stderr)
            _print_next_action(error.next_action)
        return 2
    except (OSError, RuntimeError) as exc:
        error = generate_work_package.GenerationError(
            "filesystem-error", f"work-package generation could not safely access a required path: {exc}"
        )
        if args.json:
            print(canonical_json(generate_work_package.error_document(error)))
        else:
            print(f"error: {error}", file=sys.stderr)
        return 2
    if args.json:
        print(canonical_json(result.record))
    else:
        print(f"work package: {result.record['work_package']}")
        print(f"issue: {result.record['issue']}")
        print(f"manifest: {result.record['path']} ({result.record['result']})")
        print(f"grant: {result.record['grant_id']}")
        print(f"before: {result.record['before_hash'] or 'absent'}")
        print(f"after: {result.record['after_hash']}")
        print(f"audit: {write_authorization.GRANT_LEDGER_REL}")
        print(f"command result: {result.record['command_result']}")
        for finding in result.findings:
            if getattr(finding, "severity", "error") == "info":
                print(f"info: {finding}")
    return 0


def cmd_migrate_work_package(args: argparse.Namespace) -> int:
    """Upgrade legacy bare functions under an exact issue/path write grant."""
    if not args.upgrade or args.issue is None:
        error = generate_work_package.GenerationError(
            "missing-input", "--upgrade and --issue N are required",
            ["--upgrade", "--issue N"],
        )
        if args.json:
            print(canonical_json(generate_work_package.error_document(error)))
        else:
            print(f"error: {error}", file=sys.stderr)
        return 2
    try:
        result = generate_work_package.upgrade_legacy_functions(
            workspace=args.workspace, descriptor_path=args.descriptor,
            issue=args.issue, grant_id=args.grant_id,
        )
    except generate_work_package.GenerationError as error:
        if args.json:
            print(canonical_json(generate_work_package.error_document(error)))
        else:
            print(f"error: {error}", file=sys.stderr)
        return 2
    if args.json:
        print(canonical_json(result.record))
    else:
        print(f"manifest: {result.record['path']} (upgraded)")
        print(f"grant: {result.record['grant_id']}")
        print(f"audit: {write_authorization.GRANT_LEDGER_REL}")
    return 0


def _require_crate_root_exists(crate: dict, workspace: Path) -> Path:
    diagnostics = crate_root_scope_diagnostics(workspace, {"crates": [crate]})
    if diagnostics:
        raise PipelineError("invalid crate root: " + "; ".join(diagnostics))
    crate_root = (workspace / crate["crate_dir"]).resolve()
    if not crate_root.is_dir():
        raise PipelineError(
            f"crate {crate['crate_dir']!r} in the project descriptor: crate root does not "
            f"exist or is not a directory: {crate_root}"
        )
    return crate_root


def cmd_validate_interaction(args: argparse.Namespace) -> int:
    # Discovers candidates crate-wide (any directory literally named
    # _interactions, at any depth) and rejects any that don't sit
    # directly under the crate's exact <crate_dir>/specs/_interactions
    # directory (project_descriptor.interaction_dir_for) -- external
    # review, medium severity, SECOND pass: an earlier anchored-only-the-
    # canonical-directory fix stopped a mislocated artifact from being
    # wrongly validated, but also stopped it from ever being looked at,
    # reproducing the same "zero findings" outcome by omission instead of
    # false acceptance. validate_interaction_crate() discovers first, then
    # rejects by location, so a mislocated artifact is neither accepted
    # nor invisible.
    # G15 (non-pairwise protocol coverage) is fail-closed here, not
    # deferred: for each crate, load its real interactions, use them to
    # find which protocol-debt records are themselves fully valid (their
    # own cross-reference to a real, non-pairwise interaction checked),
    # and pass that coverage set into the interaction scan so a
    # non-pairwise interaction with no valid debt record is rejected --
    # external review, high severity: this was previously assigned to
    # chainlink #21 in NOT_YET_IMPLEMENTED, but #21 is only the I-schema
    # milestone gate (all of #15-#20 landed), not an issue that itself
    # implements gates; #19's own title says "fail closed."
    # R2 (eligible-interaction coverage by boundary or reviewed exemption)
    # is the same shape, fail-closed the same way -- chainlink #46: load
    # the crate's own boundary contracts and exemptions, keep only the
    # ones that are themselves fully valid, and pass both coverage sets
    # into the scan so an eligible interaction with neither a covering
    # boundary nor a reviewed exemption is rejected.
    descriptor = load_project_descriptor(args.descriptor, args.workspace)
    evidence_ids = valid_evidence_ids(_evidence_dir_for(args.workspace))
    findings_total = []
    discovered = 0
    for crate in descriptor["crates"]:
        crate_root = _require_crate_root_exists(crate, args.workspace)
        specs_search_root = args.workspace / crate["specs_search_root"]
        interactions_by_id = load_interactions_by_id(
            _interaction_dir_for(crate, args.workspace), evidence_ids
        )
        valid_debt_interaction_ids = valid_interaction_ids_from_crate(
            crate_root, _protocol_debt_dir_for(crate, args.workspace), interactions_by_id
        )
        covering_boundary_edges = valid_boundary_edges_from_crate(
            crate_root, _boundary_dir_for(crate, args.workspace), specs_search_root, args.workspace
        )
        valid_exemption_interaction_ids = valid_exemption_interaction_ids_from_crate(
            crate_root, _exemption_dir_for(crate, args.workspace), interactions_by_id
        )
        discovered += _count_interactions(crate_root)
        findings_total.extend(
            validate_interaction_crate(
                crate_root, _interaction_dir_for(crate, args.workspace), valid_debt_interaction_ids,
                covering_boundary_edges, valid_exemption_interaction_ids, evidence_ids,
                descriptor=descriptor, workspace_root=args.workspace,
            )
        )

    errors = [f for f in findings_total if getattr(f, "severity", "error") == "error"]
    warnings = [f for f in findings_total if getattr(f, "severity", "error") == "warning"]
    infos = [f for f in findings_total if getattr(f, "severity", "error") == "info"]
    if infos:
        print(f"INFO: {len(infos)} non-blocking finding(s)")
        for f in infos:
            print(f"  - {f}")
    if warnings:
        print(f"WARNING: {len(warnings)} non-blocking finding(s)")
        for f in warnings:
            print(f"  - {f}")

    if not errors:
        print(pass_line(
            discovered, "interactions",
            "G1a/G1b (incl. computed eligibility), G4 evidence-link resolution, G5 grounding, G15 protocol coverage, and R2 coverage",
            args.workspace,
        ))
        return 0

    print(f"FAIL: {len(errors)} finding(s)")
    for f in errors:
        print(f"  - {f}")
    return 1


def cmd_validate_exemption(args: argparse.Namespace) -> int:
    # Same discover-then-reject-by-location scan as
    # cmd_validate_interaction, for <crate_dir>/specs/_exemptions.
    # R2's reference-integrity half (chainlink #46): each exemption's own
    # interaction_id must resolve to a real, boundary-required interaction
    # -- fail-closed the same way cmd_validate_protocol_debt's own
    # interaction cross-reference already is.
    descriptor = load_project_descriptor(args.descriptor, args.workspace)
    evidence_ids = valid_evidence_ids(_evidence_dir_for(args.workspace))
    findings_total = []
    discovered = 0
    for crate in descriptor["crates"]:
        crate_root = _require_crate_root_exists(crate, args.workspace)
        interactions_by_id = load_interactions_by_id(
            _interaction_dir_for(crate, args.workspace), evidence_ids
        )
        discovered += _count_exemptions(crate_root)
        findings_total.extend(
            validate_exemption_crate(crate_root, _exemption_dir_for(crate, args.workspace), interactions_by_id)
        )

    if not findings_total:
        print(pass_line(
            discovered, "exemptions", "G1a/G1b (incl. interaction cross-reference)", args.workspace
        ))
        return 0

    print(f"FAIL: {len(findings_total)} finding(s)")
    for f in findings_total:
        print(f"  - {f}")
    return 1


def cmd_validate_protocol_debt(args: argparse.Namespace) -> int:
    # Same discover-then-reject-by-location scan as
    # cmd_validate_interaction/cmd_validate_exemption, for
    # <crate_dir>/specs/_protocol_debt, plus the same interaction
    # cross-reference cmd_validate_interaction's G15 check relies on.
    descriptor = load_project_descriptor(args.descriptor, args.workspace)
    evidence_ids = valid_evidence_ids(_evidence_dir_for(args.workspace))
    findings_total = []
    discovered = 0
    for crate in descriptor["crates"]:
        crate_root = _require_crate_root_exists(crate, args.workspace)
        interactions_by_id = load_interactions_by_id(
            _interaction_dir_for(crate, args.workspace), evidence_ids
        )
        discovered += _count_protocol_debt(crate_root)
        findings_total.extend(
            validate_protocol_debt_crate(
                crate_root, _protocol_debt_dir_for(crate, args.workspace), interactions_by_id
            )
        )

    if not findings_total:
        print(pass_line(
            discovered, "protocol-debt records", "G1a/G1b (incl. interaction cross-reference)", args.workspace
        ))
        return 0

    print(f"FAIL: {len(findings_total)} finding(s)")
    for f in findings_total:
        print(f"  - {f}")
    return 1


def cmd_validate_bridge(args: argparse.Namespace) -> int:
    # Same discover-then-reject-by-location scan as
    # cmd_validate_interaction/cmd_validate_exemption/
    # cmd_validate_protocol_debt, for <crate_dir>/specs/_bridges, plus
    # the G2 boundary cross-reference validate_bridge.py's own
    # check_boundary_cross_reference needs: only boundaries that are
    # themselves fully valid (schema + naming) are trusted, the same
    # "must be genuinely valid, not just present" bar every other
    # cross-reference in this pipeline applies.
    descriptor = load_project_descriptor(args.descriptor, args.workspace)
    findings_total = []
    discovered = 0
    for crate in descriptor["crates"]:
        crate_root = _require_crate_root_exists(crate, args.workspace)
        specs_search_root = args.workspace / crate["specs_search_root"]
        boundaries_by_id = load_boundaries_by_id(
            _boundary_dir_for(crate, args.workspace), specs_search_root, args.workspace
        )
        discovered += _count_bridges(crate_root)
        findings_total.extend(
            validate_bridge_crate(crate_root, _bridge_dir_for(crate, args.workspace), boundaries_by_id)
        )

    if not findings_total:
        print(pass_line(
            discovered, "bridges",
            "G1a/G1b (incl. conclusion consistency, the compilable fragment) and G2 boundary cross-reference",
            args.workspace,
        ))
        return 0

    print(f"FAIL: {len(findings_total)} finding(s)")
    for f in findings_total:
        print(f"  - {f}")
    return 1


def cmd_extract_c_static(args: argparse.Namespace) -> int:
    """Stage 8A: generate one C_static report per descriptor crate
    (chainlink #24). Output goes to ci/results/c_static/<crate>.json --
    a generated CI observation, never under crates/*/specs/**, which the
    descriptor's write_set marks protected precisely because specs are
    hand-authored and promoted.

    The target triple is a required argument, never defaulted: C is
    configuration-relative (plan.md §5), and an invented target would
    make R1's own configuration comparison meaningless. An existing
    report at the output path is passed back in as `--previous` so a
    human-set risk tier survives re-extraction (extractor defaults are
    re-derived, as they should be)."""
    descriptor = load_project_descriptor(args.descriptor, args.workspace)
    workspace = _require_workspace_root_exists(args.workspace)
    out_dir = _callsite_report_dir_for(workspace)
    config_scope = {
        "target": args.target,
        "features": sorted(set(args.feature)),
        "cfg": sorted(set(args.cfg)),
    }

    for crate in descriptor["crates"]:
        crate_root = _require_crate_root_exists(crate, workspace)
        report_id = crate["crate_dir"].replace("/", "_")
        out_path = out_dir / f"{report_id}.json"
        previous = None
        if out_path.exists():
            try:
                previous = json.loads(out_path.read_text())
            except json.JSONDecodeError:
                previous = None
        try:
            report = extract_c_static_crate(
                crate_root, workspace, report_id, crate["crate_dir"], config_scope, previous,
                specs_search_root=workspace / crate["specs_search_root"],
            )
        except ExtractionError as e:
            raise PipelineError(str(e))
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2) + "\n")
        coverage = report["callsite_coverage"]
        print(
            f"wrote {out_path}: {coverage['discovered']} discovered, {coverage['resolved']} resolved, "
            f"{coverage['unresolved']} unresolved "
            f"({report['coverage_scope']['completeness_claim']})"
        )
    return 0


def cmd_extract_scope(args: argparse.Namespace) -> int:
    """Stage 8A: compute one cluster's reviewed scope result (plan.md §8.6,
    chainlink #218).

    The promoted declaration lives in the cluster's closure profile; this
    command only computes its source/config-bound counterpart. With
    ``--check`` it re-opens an existing result and fails closed on any
    stale declaration, source, build or evidence binding; it never rewrites
    one in that mode.
    """
    descriptor = load_project_descriptor(args.descriptor, args.workspace)
    workspace = _require_workspace_root_exists(args.workspace)
    if args.check:
        findings = scope_analysis.validate_scope_result(
            workspace, args.cluster, args.out, descriptor=descriptor
        )
        if findings:
            print(f"FAIL: {len(findings)} finding(s)")
            for finding in findings:
                print(f"  - {finding}")
            return 1
        print(f"OK: scope result for {args.cluster} is fresh and internally consistent")
        return 0
    try:
        result = scope_analysis.compute_scope(
            workspace,
            args.cluster,
            descriptor=descriptor,
            compiler_evidence_path=args.compiler_evidence,
        )
        path = scope_analysis.write_scope_result(workspace, args.cluster, result, args.out)
    except ScopeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(
        f"wrote {path}: {result['summary']['sites']['reachable']} reachable, "
        f"{result['summary']['sites']['outside']} outside, "
        f"{result['summary']['sites']['indeterminate']} indeterminate site(s)"
    )
    return 0


def cmd_validate_callsites(args: argparse.Namespace) -> int:
    # Workspace-level like validate-evidence: one ci/results/c_static
    # directory per workspace, not one per crate (each report names its
    # own crate_dir). No descriptor is needed to resolve anything.
    workspace_root = _require_workspace_root_exists(args.workspace)
    findings = validate_callsites_workspace(workspace_root, _callsite_report_dir_for(workspace_root))

    if not findings:
        print(pass_line(
            _count_callsite_reports(workspace_root), "C_static reports",
            "G1a/G1b (incl. recomputed callsite coverage and callee shapes)", workspace_root,
        ))
        return 0

    print(f"FAIL: {len(findings)} finding(s)")
    for f in findings:
        print(f"  - {f}")
    return 1


def _write_callsite_spot_check_remedy(workspace: Path, error) -> None:
    """Write the pending-human step for a sampled call-site decision (#297).

    The remedy is only ever produced for :class:`SpotCheckRequired`, i.e.
    after the lane and consumption checks passed, so confirming it does let
    the unchanged decision proceed. A failure to write the remedy is reported
    as a warning rather than masking the refusal itself.
    """
    artifact = getattr(error, "artifact", None) or {}
    try:
        acceptance_policy.write_pending_step(
            workspace,
            stage="stage-8a",
            artifact_path=artifact["path"],
            artifact_sha256=artifact["sha256"],
            reason=str(error),
            command=(
                "ligature spot-check-approval "
                f"--verification-id {shlex.quote(error.verification_id)} "
                f"--batch-id {shlex.quote(getattr(error, 'batch_id', None) or '<batch>')} "
                '--decision confirm --reviewer "$REVIEWER" '
                '--signing-key "$POLICY_SIGNING_KEY" '
                '--allowed-signers "$POLICY_ALLOWED_SIGNERS"'
            ),
            policy=error.policy,
            verification_id=error.verification_id,
        )
    except (KeyError, OSError, AcceptanceError) as exc:
        print(
            f"warning: could not record the pending spot-check step: {exc}",
            file=sys.stderr,
        )


def cmd_decide_callsites(args: argparse.Namespace) -> int:
    """`ligature decide-callsites --decisions <file> --reviewer <name>
    [--issuer-kind human|verifier-agent] [--verification-id VR-...]
    [--policy PATH] [--decided-at YYYY-MM-DD]` (chainlink #211, #292): the
    sanctioned writer for Stage 8A's risk tiers.

    Every decision's `callsite_id` is resolved against a currently valid
    C_static report before anything is written -- an unknown id, a stale
    source binding, or an ambiguous id across two reports refuses the whole
    set. Reports are written atomically and the decision ledger entry is
    appended last, so a failure leaves the workspace either unchanged or in
    the fail-closed state `validate-callsites` names explicitly.

    `--issuer-kind verifier-agent` is bounded to low-tier decisions under a
    signed policy rule, with a passing separated verification record under
    that same policy; the entry and review block carry its id and the policy
    hash, and the signed `spot_check_rate` can route the decision to a human
    spot-check before it is recorded. Chainlink #297: the lane, the one-shot
    consumption check and target resolution run before that deterministic
    sample, a missing spot-check writes the pending remedy, and a rejected
    spot-check is terminal (no confirmation remedy) for its exact binding.

    Exit codes: 0 recorded; 2 invalid/refused input or a report set that is
    not currently valid (the author must fix or refresh it first)."""
    workspace = _require_workspace_root_exists(args.workspace)
    report_dir = _callsite_report_dir_for(workspace)
    if not report_dir.is_dir():
        print(
            f"error: no C_static reports at {report_dir} -- run "
            "`ligature extract-c-static --target <target-triple>` first; a risk decision "
            "needs a current observation to attach to",
            file=sys.stderr,
        )
        return 2

    # Provenance gaps are deliberately excluded here: repairing a report whose
    # human tiers predate the ledger is this command's job. Every other G1b
    # error (naming, identity, stale source binding, recomputed coverage and
    # callee shapes) is still fatal -- a decision never lands in a report the
    # read-only validators would refuse.
    findings = validate_callsites_workspace(
        workspace, report_dir, require_decision_provenance=False
    )
    errors = [finding for finding in findings if finding.severity == "error"]
    if errors:
        print(
            f"error: {len(errors)} C_static report finding(s) must be fixed before a risk "
            "decision can be recorded:",
            file=sys.stderr,
        )
        for finding in errors[:10]:
            print(f"  - {finding}", file=sys.stderr)
        if len(errors) > 10:
            print(f"  ... and {len(errors) - 10} more", file=sys.stderr)
        print(
            "Run `ligature validate-callsites`, then `ligature extract-c-static` if the "
            "observation is stale; nothing was written.",
            file=sys.stderr,
        )
        return 2

    reports = load_callsite_reports(workspace, require_decision_provenance=False)
    if not reports:
        print(
            f"error: no valid C_static report under {report_dir} -- run "
            "`ligature extract-c-static --target <target-triple>` first",
            file=sys.stderr,
        )
        return 2

    try:
        raw_decisions = Path(args.decisions)
        decisions_path = (
            raw_decisions if raw_decisions.is_absolute() else workspace / raw_decisions
        )
        try:
            decisions_path.resolve().relative_to(workspace.resolve())
        except ValueError:
            raise CallsiteDecisionError(
                f"decisions file {decisions_path} is outside the workspace {workspace} -- "
                "refusing"
            )
        if args.issuer_kind == callsite_decisions.ISSUER_KIND_HUMAN and (
            args.verification_id is not None or args.policy is not None
        ):
            raise CallsiteDecisionError(
                "--verification-id/--policy are only meaningful with --issuer-kind "
                "verifier-agent; a human call-site decision does not claim an agent verification"
            )
        decisions = callsite_decisions.load_decisions_file(decisions_path)
        verification_record = None
        policy = None
        descriptor = None
        if args.issuer_kind == callsite_decisions.ISSUER_KIND_VERIFIER_AGENT:
            if not args.verification_id:
                print(
                    "error: --issuer-kind verifier-agent requires --verification-id naming a "
                    "passing verification record under the signed policy (chainlink #292)",
                    file=sys.stderr,
                )
                return 2
            descriptor = load_project_descriptor(
                args.descriptor or (workspace / "project-descriptor.json"), workspace
            )
            policy_path = Path(args.policy) if args.policy else None
            if policy_path is not None and not policy_path.is_absolute():
                policy_path = workspace / policy_path
            policy = acceptance_policy.load_policy(
                workspace, descriptor, policy_path=policy_path
            )
            records, problems = acceptance_policy.read_verification_records(workspace)
            if problems:
                raise CallsiteDecisionError(
                    "the verification directory contains unusable records, so no call-site "
                    "decision can rely on it:\n"
                    + "\n".join(f"  - {problem}" for problem in problems)
                )
            verification_record = next(
                (
                    item
                    for item in records
                    if item.get("verification_id") == args.verification_id
                ),
                None,
            )
            if verification_record is None:
                raise CallsiteDecisionError(
                    f"no verification record with id {args.verification_id!r} exists in "
                    f"{acceptance_policy.VERIFICATION_DIR_REL}"
                )
        entry, report_count = callsite_decisions.apply_decisions(
            workspace_root=workspace,
            reports=reports,
            decisions=decisions,
            reviewer=args.reviewer,
            issuer_kind=args.issuer_kind,
            decided_at=args.decided_at,
            verification_record=verification_record,
            policy=policy,
            descriptor=descriptor,
        )
    except callsite_decisions.SpotCheckRequired as e:
        # Chainlink #297: the shared preflight refused for a missing human
        # spot-check *after* validating the whole lane, so this remedy is the
        # only remaining step and not a promise the command will break.
        _write_callsite_spot_check_remedy(workspace, e)
        print(f"error: {e}", file=sys.stderr)
        return 2
    except callsite_decisions.SpotCheckRejected as e:
        # Terminal: no confirmation remedy, because no human confirm can
        # legitimately override a rejection of this exact binding.
        print(f"error: {e}", file=sys.stderr)
        return 2
    except (CallsiteDecisionError, OSError, AcceptanceError, PipelineError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    tallies: dict[str, int] = {}
    for decision in entry["decisions"]:
        tallies[decision["risk_tier"]] = tallies.get(decision["risk_tier"], 0) + 1
    summary = ", ".join(f"{tier}={count}" for tier, count in sorted(tallies.items()))
    print(
        f"recorded {len(entry['decisions'])} call-site risk decision(s) across "
        f"{report_count} report(s): {summary}"
    )
    print(
        f"reviewer: {entry['reviewer']} at {entry['decided_at']} "
        f"(issuer kind: {entry['issuer_kind']})"
    )
    print(f"log: {callsite_decisions.decision_log_path(workspace)}")
    return 0


def cmd_render_witness(args: argparse.Namespace) -> int:
    """chainlink #28: dispatch a witness's already-validated canonical
    result through the renderer contract (scripts/witness_renderer.py)
    and write its SVG. Fails loudly and writes nothing on any of: no
    genuinely valid canonical result for this witness_id, an unregistered
    renderer, or a renderer that cannot honestly handle the result's
    shape (never a degraded substitute). Prints the `output` block
    (path/render_hash/renderer_actual) a witness spec draft would quote."""
    workspace = _require_workspace_root_exists(args.workspace)
    try:
        output = generate_witness(workspace, args.witness_id, args.renderer)
    except GenerationError as e:
        raise PipelineError(str(e))
    print(json.dumps(output, indent=2))
    return 0


def cmd_validate_witness(args: argparse.Namespace) -> int:
    """chainlink #27: G1a/G1b over witness specs, plus G2 -- the query
    must resolve to a `pure: true` query in the concept's own spec --
    and the canonical results under ci/results/witnesses/, whose
    value_domain and value_hash are recomputed.

    Crate-scoped like validate-interaction: a witness is over one
    concept's query, and a concept lives in a crate. G18 coverage (#29),
    G19 determinism (#30) and G20 degeneracy (#31) are separate gates and
    are deliberately not here."""
    descriptor = load_project_descriptor(args.descriptor, args.workspace)
    workspace = _require_workspace_root_exists(args.workspace)
    findings_total = []
    discovered = 0
    for crate in descriptor["crates"]:
        crate_root = _require_crate_root_exists(crate, workspace)
        specs_search_root = workspace / crate["specs_search_root"]
        discovered += _count_witnesses(crate_root)
        findings_total.extend(
            validate_witness_crate(
                crate_root, _witness_dir_for(crate, workspace), specs_search_root, workspace
            )
        )

    findings_total.extend(validate_witness_results(workspace))
    discovered += _count_witness_results(workspace)

    errors = [f for f in findings_total if f.severity == "error"]
    infos = [f for f in findings_total if f.severity == "info"]

    if infos:
        print(f"INFO: {len(infos)} non-blocking finding(s)")
        for f in infos:
            print(f"  - {f}")

    if not errors:
        print(pass_line(
            discovered, "witness artifacts", "G1a/G1b and G2 pure-query resolution", workspace
        ))
        return 0

    print(f"FAIL: {len(errors)} finding(s)")
    for f in errors:
        print(f"  - {f}")
    return 1


def cmd_validate_gold_set(args: argparse.Namespace) -> int:
    # Workspace-level like validate-closure: one gold set per cluster,
    # and a cluster spans crates. No descriptor is needed to resolve
    # anything here -- the track check belongs to measurement, which is
    # where a descriptor is actually read.
    workspace_root = _require_workspace_root_exists(args.workspace)
    findings = validate_gold_set_workspace(workspace_root, _gold_set_dir_for(workspace_root))

    if not findings:
        print(pass_line(
            _count_gold_sets(workspace_root), "gold sets",
            "G1a/G1b (scope, provenance and edge discipline)", workspace_root,
        ))
        return 0

    print(f"FAIL: {len(findings)} finding(s)")
    for f in findings:
        print(f"  - {f}")
    return 1


def cmd_measure_gold_set(args: argparse.Namespace) -> int:
    """chainlink #26: measure the accepted interaction set against a
    human gold set -- precision, recall, and the omission count that
    keeps the other two honest.

    Not a gate: a non-zero omission count is a finding a human reads, not
    a block. What fails is being unable to measure at all."""
    descriptor = load_project_descriptor(args.descriptor, args.workspace)
    workspace = _require_workspace_root_exists(args.workspace)
    measurements, findings = measure_gold_set_workspace(workspace, descriptor, write=not args.no_write)
    return report_gold_set_measurements(measurements, findings, workspace)


def cmd_check_bridges(args: argparse.Namespace) -> int:
    """Stage 8A (chainlink #47): compile every promoted bridge's
    bridge_logic to a harness for the verifier that owns its cluster,
    write it under ci/harness/, dispatch it to the configured
    verifier_backends command, and record the verdict at
    ci/results/bridge_checks/<bridge_id>.json.

    Generation always happens; dispatch happens only where a backend is
    configured. Anything that could not be checked is a finding and no
    record -- a bridge with no record blocks at gate-g9, which is the
    honest outcome for a bridge nothing verified."""
    descriptor = load_project_descriptor(args.descriptor, args.workspace)
    workspace = _require_workspace_root_exists(args.workspace)
    written, findings = check_bridges_g9(workspace, descriptor)

    for path in written:
        print(f"wrote {path}")
    if not findings:
        print(f"OK: {len(written)} artifact(s) written; every promoted bridge compiled and was dispatched")
        return 0

    print(f"FAIL: {len(findings)} finding(s)")
    for finding in findings:
        print(f"  - {finding}")
    return 1


def cmd_gate_g9(args: argparse.Namespace) -> int:
    """Stage 8A's G9 (chainlink #47): recompile each promoted bridge and
    check that the recorded verifier result is demonstrably about THAT
    bridge -- harness on disk unchanged from the recompilation, recorded
    harness hash equal to the recomputed one, owning verifier, passing
    claim, and no work-package assurance report asserting a bridge_record
    that disagrees with the check."""
    descriptor = load_project_descriptor(args.descriptor, args.workspace)
    workspace = _require_workspace_root_exists(args.workspace)
    findings, discovered = gate_g9_workspace(workspace, descriptor)
    return report_g9_findings(findings, discovered, workspace)


def cmd_validate_closure(args: argparse.Namespace) -> int:
    # Workspace-level like validate-evidence: specs/_closure/ holds one
    # profile (and at most one degradation record) per cluster, and a
    # cluster spans crates by construction. No descriptor is needed.
    workspace_root = _require_workspace_root_exists(args.workspace)
    findings = validate_closure_workspace(workspace_root, _closure_dir_for(workspace_root))

    if not findings:
        print(pass_line(
            _count_closure_artifacts(workspace_root), "closure artifacts",
            "G1a/G1b and G17 profile/record consistency", workspace_root,
        ))
        return 0

    print(f"FAIL: {len(findings)} finding(s)")
    for f in findings:
        print(f"  - {f}")
    return 1


def cmd_gate_g14(args: argparse.Namespace) -> int:
    """Stage 8C's release closure (chainlink #25). Fails closed on
    nothing to close: a release gate that reports OK over zero clusters
    would be the #48 vacuity in its most dangerous position.

    Loads the project descriptor so gate_g14_workspace can resolve each
    bridge's own crate's boundary contracts for its G2 check (external
    review, high severity: an earlier version validated bridges with no
    boundary context at all, which degrades G2 to a non-blocking info
    note and let a cluster close over a bridge whose boundary_id resolved
    nowhere)."""
    descriptor = load_project_descriptor(args.descriptor, args.workspace)
    workspace = _require_workspace_root_exists(args.workspace)
    if not _closure_dir_for(workspace).is_dir():
        raise PipelineError(
            f"no closure directory at {_closure_dir_for(workspace)} -- a release gate "
            "with nothing to close is not a pass; draft a closure profile per "
            "cluster with `ligature draft 3 closure-profile-drafting <target> --var work_packages=<JSON array of WP ids>`, "
            "then have a human approve it with "
            "`ligature approve <target> --reviewer <human>`",
            next_action=next_action.closure_profile_next_action(),
        )
    outcomes, workspace_findings = gate_g14_workspace(workspace, descriptor)
    return report_g14_outcomes(outcomes, workspace_findings, as_json=getattr(args, "json", False))


def cmd_select_pilot_cluster(args: argparse.Namespace) -> int:
    """Pilot-cluster selection rubric (chainlink #4, plan.md §14):
    mechanized, verifier-agnostic ranking of every candidate cluster
    reachable from the descriptor's own crates, applied fresh to
    whichever project's descriptor and workspace are supplied -- never a
    fixed-name table."""
    descriptor = load_project_descriptor(args.descriptor, args.workspace)
    workspace = _require_workspace_root_exists(args.workspace)
    candidates, ranked, findings = select_pilot(workspace, descriptor)
    print(_render_pilot_report(candidates, ranked, findings))
    return _pilot_exit_code_for(ranked, findings)


def cmd_gate_g18(args: argparse.Namespace) -> int:
    """Stage 4's G18 (chainlink #29): every query marked
    witness_required has a witness spec and a generated rendering,
    checked against the declared feature set only (plan.md §16.2)."""
    descriptor = load_project_descriptor(args.descriptor, args.workspace)
    workspace = _require_workspace_root_exists(args.workspace)
    findings, discovered = gate_g18_workspace(workspace, descriptor)
    return report_g18_findings(findings, discovered, workspace)


def cmd_gate_g19(args: argparse.Namespace) -> int:
    """Stage 8A/CI's G19 (chainlink #30): dispatch the descriptor's
    witness_backend fresh for every genuinely valid witness spec and
    compare the regenerated value_hash against determinism.value_hash
    -- never render_hash (plan.md §16.2)."""
    descriptor = load_project_descriptor(args.descriptor, args.workspace)
    workspace = _require_workspace_root_exists(args.workspace)
    findings, discovered = gate_g19_workspace(workspace, descriptor)
    return report_g19_findings(findings, discovered, workspace)


def cmd_gate_g20(args: argparse.Namespace) -> int:
    """Stage 4.5's G20 (chainlink #31): every genuinely valid witness
    declaring value_distribution: must-vary must not measure a constant
    result, and fixture_family/coverage_region must agree workspace-wide
    -- both WARN severity (plan.md §12's gate table), exit code
    distinguishing pass/warn/blocked three ways like gate-r1-g16's own
    EXIT_DECISION_REQUIRED tier."""
    descriptor = load_project_descriptor(args.descriptor, args.workspace)
    workspace = _require_workspace_root_exists(args.workspace)
    findings, discovered = gate_g20_workspace(workspace, descriptor)
    return report_g20_findings(findings, discovered, workspace)


def cmd_generate_feature_ledger(args: argparse.Namespace) -> int:
    """Stage 4.5's feature ledger generator (chainlink #34, plan.md
    §16.4): a GENERATED, READ-ONLY projection at
    ci/results/feature_ledger.json, one entry per declared
    (witness_required: true) feature, reusing G18/G19/G20 for real
    rather than re-deriving their dispositions. Never consulted by
    satisfies()/assurance/closure computation; refuses to write a
    schema-invalid result rather than ever producing one. Refuses (chainlink
    #88) to overwrite an assurance report already at the destination:
    run `record-assurance` after `report feature-ledger`, or point the
    manifest's report.emit at a free ci/results/*.json path."""
    descriptor = load_project_descriptor(args.descriptor, args.workspace)
    workspace = _require_workspace_root_exists(args.workspace)
    try:
        destination = write_feature_ledger(workspace, descriptor)
    except FeatureLedgerGenerationError as e:
        raise PipelineError(str(e))
    count = len(json.loads(destination.read_text())["features"])
    if count == 0:
        print(f"wrote {destination} (0 declared features -- nothing to check)")
    else:
        print(f"wrote {destination} ({count} declared feature(s))")
    return 0


def cmd_generate_contact_sheet(args: argparse.Namespace) -> int:
    """Stage 4.5's contact sheet generator (chainlink #32, plan.md
    §16.3): a GENERATED, READ-ONLY review surface at
    docs/witnesses/_contact_sheet.svg, one panel per declared
    (witness_required: true) feature, built over a fresh
    generate_feature_ledger.generate_ledger() call -- never a stale
    ci/results/feature_ledger.json. Same reuse discipline as
    generate-feature-ledger: refuses to build over an ambiguous
    declaration or a ledger that fails its own schema, and writes
    atomically so a failed generation leaves the previous complete
    contact sheet untouched."""
    descriptor = load_project_descriptor(args.descriptor, args.workspace)
    workspace = _require_workspace_root_exists(args.workspace)
    try:
        destination, count = write_contact_sheet(workspace, descriptor)
    except FeatureLedgerGenerationError as e:
        raise PipelineError(str(e))
    if count == 0:
        print(f"wrote {destination} (0 declared features -- nothing to check)")
    else:
        print(f"wrote {destination} ({count} declared feature(s))")
    return 0


def cmd_gate_r1_g16(args: argparse.Namespace) -> int:
    """Stage 8A's R1 + G16 (chainlink #24). Exit codes remain three-valued:
    0 accepted under the current project policy, 1 blocked, or 3 when a
    human risk decision is outstanding. The text and optional JSON result
    separately report target resolution and interaction reconciliation."""
    descriptor = load_project_descriptor(args.descriptor, args.workspace)
    workspace = _require_workspace_root_exists(args.workspace)
    if not _callsite_report_dir_for(workspace).is_dir():
        raise PipelineError(
            f"no C_static reports at {_callsite_report_dir_for(workspace)} -- run "
            "`ligature extract-c-static --target <target-triple>` first; "
            "an empty reconciliation is not a pass"
        )
    interaction_dirs = {
        crate["crate_dir"]: _interaction_dir_for(crate, workspace) for crate in descriptor["crates"]
    }
    interaction_policy = descriptor.get("interaction_policy", {})
    findings, counts = gate_r1_g16_workspace(
        workspace,
        interaction_dirs,
        require_complete_reconciliation=interaction_policy.get("require_complete_reconciliation", False),
    )
    return report_r1_g16_findings(findings, counts, as_json=getattr(args, "json", False))


def _require_workspace_root_exists(workspace: Path) -> Path:
    if not workspace.is_dir():
        raise PipelineError(f"workspace root does not exist or is not a directory: {workspace}")
    return workspace


def cmd_validate_evidence(args: argparse.Namespace) -> int:
    # Evidence is workspace-level, not crate-scoped (see
    # project_descriptor.evidence_dir_for's own docstring) -- one scan,
    # not a per-crate loop the way validate-interaction/-exemption/
    # -protocol-debt work. No project descriptor is needed at all: there
    # is nothing crate-specific to resolve.
    workspace_root = _require_workspace_root_exists(args.workspace)
    findings = validate_evidence_workspace(workspace_root, _evidence_dir_for(workspace_root))

    if not findings:
        print(pass_line(_count_evidence(workspace_root), "evidence records", "G1a/G1b", workspace_root))
        return 0

    print(f"FAIL: {len(findings)} finding(s)")
    for f in findings:
        print(f"  - {f}")
    return 1


def cmd_validate_conflict_resolution(args: argparse.Namespace) -> int:
    # Same workspace-level scope as cmd_validate_evidence. G11 (unresolved
    # conflicts block) and the evidence cross-reference are both real,
    # fail-closed checks here -- not deferred the way #19's G15 initially
    # (and wrongly) was.
    workspace_root = _require_workspace_root_exists(args.workspace)
    evidence_ids = valid_evidence_ids(_evidence_dir_for(workspace_root))
    findings = validate_conflict_resolution_workspace(
        workspace_root, _conflict_dir_for(workspace_root), evidence_ids
    )

    errors = [f for f in findings if f.severity == "error"]
    infos = [f for f in findings if f.severity == "info"]

    if infos:
        print(f"INFO: {len(infos)} non-blocking finding(s)")
        for f in infos:
            print(f"  - {f}")

    if not errors:
        print(pass_line(
            _count_conflicts(workspace_root), "conflict-resolution records", "G1a/G1b/G11", workspace_root
        ))
        return 0

    print(f"FAIL: {len(errors)} finding(s)")
    for f in errors:
        print(f"  - {f}")
    return 1


def cmd_draft(args: argparse.Namespace) -> int:
    descriptor = load_project_descriptor(args.descriptor, args.workspace)
    _require_target_in_workspace(args.target, args.workspace, descriptor)
    backend = descriptor.get("llm_backend", {"kind": "manual"})

    # chainlink #105: the template name is resolved through
    # draft_templates' registry, not by building a path and reporting the
    # file it failed to find. A bare `no template at
    # <extracted-tmpdir>/prompts/stage-3-bridge-drafting.md` names a path
    # the caller never typed, in a directory that did not exist when they
    # ran the command, and offers no way forward -- a pilot's only
    # alternative to guessing names was to guess them. The registry is the
    # same list `draft --help` prints and `init` copies, so the three
    # cannot drift (draft_templates.py's own docstring).
    template = draft_template_find(args.stage, args.template_name)
    if template is None:
        raise PipelineError(unknown_template_error(args.stage, args.template_name))
    # Decide whether this destination is writable before rendering a prompt
    # or invoking an LLM. `draft` is itself a writer: crate membership alone
    # is not the write-set authority. Canonical artifact destinations in a
    # protected tree remain available through this reviewed pipeline route;
    # other protected writes belong to commands with an explicit grant
    # consumer, and grants cannot authorize arbitrary draft destinations.
    _require_closure_artifact_protected(args.target, args.workspace, descriptor)
    _require_draft_destination_write_scope(args.target, args.workspace, descriptor)
    validate_fn = _select_draft_validate_fn(args.target, args.workspace, descriptor)
    template_path = PROMPTS / template.filename
    if not template_path.exists():
        # A registered template whose prompt file is not in the bundle: a
        # packaging defect, not a user error, so it says so rather than
        # reading as "that template does not exist".
        raise PipelineError(
            f"registered stage-{template.stage} template {template.name!r} has no prompt at "
            f"{template_path} -- this is a packaging defect in the installed binary, not a "
            "bad template name; the registry entry is scripts/draft_templates.py's own"
        )

    variables = dict(pair.split("=", 1) for pair in args.var)
    if template.name == "interaction-drafting":
        # This input is policy-bearing, so it comes from the validated
        # descriptor rather than caller-supplied --var text. The validator
        # independently checks the generated reliance against the same
        # descriptor after the backend returns.
        variables["verifier_policy"] = json.dumps(
            descriptor.get("verifier_policy") or {}, sort_keys=True, separators=(",", ":")
        )
    if template.name == "closure-profile-drafting":
        if "work_packages" not in variables:
            raise PipelineError(
                "closure-profile-drafting needs an explicit --var work_packages=<JSON array> "
                "from approved Stage 7 plan ids (profile-first) or generated manifests "
                "(manifest-first)"
            )
        try:
            work_packages = json.loads(variables["work_packages"])
        except json.JSONDecodeError as exc:
            raise PipelineError(
                "closure-profile-drafting --var work_packages must be a JSON array of WP ids"
            ) from exc
        if (
            not isinstance(work_packages, list)
            or not work_packages
            or any(
                not isinstance(work_package, str)
                or re.fullmatch(r"WP-[A-Z][A-Z0-9-]*", work_package) is None
                for work_package in work_packages
            )
            or len(work_packages) != len(set(work_packages))
        ):
            raise PipelineError(
                "closure-profile-drafting --var work_packages must be a non-empty JSON array "
                "of unique WP- ids"
            )
        variables["work_packages"] = json.dumps(work_packages, separators=(",", ":"))
    prompt = render_prompt(template_path, variables)

    if backend["kind"] == "manual":
        print(prompt)
        print("\n--- paste the model's JSON-only response, then EOF (ctrl-D) ---", file=sys.stderr)
        raw = sys.stdin.read()
    else:
        raw = invoke_llm_backend(backend, prompt)

    data = parse_llm_json_output(raw)

    # plan.md §6.1: generated output is immediately run through its
    # schema/naming checks, workspace evidence-link resolution and any
    # descriptor-backed policy checks for fast local feedback, full Stage 4
    # adjudication unchanged. Failed
    # candidates never reach disk, so the ordinary .draft suffix continues
    # to mean "ready for human review", not "generation failed".
    findings = validate_fn(args.target, data)
    errors = [f for f in findings if getattr(f, "severity", "error") == "error"]
    infos = [f for f in findings if getattr(f, "severity", "error") == "info"]
    warnings = [f for f in findings if getattr(f, "severity", "error") == "warning"]

    if infos:
        print(f"INFO: {len(infos)} non-blocking finding(s)")
        for f in infos:
            print(f"  - {f}")

    if warnings:
        print(f"WARNING: {len(warnings)} non-blocking finding(s)")
        for f in warnings:
            print(f"  - {f}")

    if errors:
        print(f"FAIL: generated draft has {len(errors)} immediate validation finding(s) -- fix before approve()")
        for f in errors:
            print(f"  - {f}")
        return 1

    draft_path = stage_draft(data, args.target)
    print(f"staged draft: {draft_path}")
    print("OK: generated draft passed its immediate checks")
    return 0


def _require_closure_artifact_protected(
    target: Path, workspace: Path, descriptor: dict
) -> None:
    """Require the canonical ``specs/_closure/`` artifacts to be protected.

    A closure profile or degradation record is a protected pipeline artifact:
    the only sanctioned way to create one is ``draft`` followed by the human
    ``approve`` checkpoint, and ``write-set-check`` / ``authorize-write`` can
    only enforce that boundary when a ``write_set.protected_roots`` pattern
    covers its canonical path. If the descriptor instead makes the path
    writable through ``allowed_roots`` (or declares no root at all), drafting
    or approving would imply the profile is protected while any agent could
    hand-write it -- the prerequisite reported from the M4 pilot (chainlink
    #131, follow-up to upstream #134).

    ``allowed_roots`` wins over ``protected_roots`` everywhere else in the
    write-set implementation (``write-set-check`` and ``authorize-write``),
    so a path covered by both is still ordinary writable space. This guard
    follows the same precedence: it refuses allowed coverage even when a
    protected pattern also names the path, rather than trusting protection
    the rest of the system does not enforce. (The descriptor loader rejects
    an overlapping declaration first in normal CLI use; this keeps the guard
    correct for any caller that supplies an already-loaded descriptor.)

    Refuse before prompt rendering/staging so the operator learns the
    prerequisite from the command that would otherwise create the artifact,
    and name the only sanctioned remediation.
    """
    closure_dir = _closure_dir_for(workspace)
    try:
        target.resolve().relative_to(closure_dir)
    except (OSError, ValueError):
        return
    try:
        rel = target.resolve().relative_to(workspace.resolve()).as_posix()
    except (OSError, ValueError) as exc:
        raise PipelineError(
            f"closure artifact target {target} cannot be resolved inside workspace {workspace} -- refusing"
        ) from exc
    write_set_data = descriptor.get("write_set")
    write_set_data = write_set_data if isinstance(write_set_data, dict) else {}
    allowed_roots = [
        pattern for pattern in (write_set_data.get("allowed_roots") or [])
        if isinstance(pattern, str)
    ]
    protected_roots = [
        pattern for pattern in (write_set_data.get("protected_roots") or [])
        if isinstance(pattern, str)
    ]
    allowed_covering = [
        pattern
        for pattern in allowed_roots
        if write_set._pattern_covers_path(pattern, rel)
    ]
    protected_covering = [
        pattern
        for pattern in protected_roots
        if write_set._pattern_covers_path(pattern, rel)
    ]

    protection_action = next_action.make_next_action(
        kind="human-decision",
        description=(
            "Declare the canonical closure-artifact directory protected before "
            "drafting or approving a closure profile."
        ),
        missing=(
            "a write_set.protected_roots pattern covering "
            "specs/_closure/<cluster>.json with no write_set.allowed_roots "
            "pattern covering it"
        ),
        supplied_by="human",
        prerequisite=[
            next_action.make_prerequisite(
                missing=(
                    "the user-owned project descriptor's write_set declares "
                    "specs/_closure/** as protected and not allowed"
                ),
                supplied_by="human",
            ),
            next_action.make_prerequisite(
                missing="the agent-drafted closure profile",
                supplied_by="agent",
                command=(
                    "ligature draft 3 closure-profile-drafting <target> "
                    "--var cluster=<cluster> --var 'work_packages=[<approved plan ids>]'"
                ),
            ),
            next_action.make_prerequisite(
                missing="human approval of the drafted closure profile",
                supplied_by="human",
                command="ligature approve <target> --reviewer <human>",
            ),
        ],
    )

    if allowed_covering:
        allowed_list = ", ".join(repr(pattern) for pattern in allowed_covering)
        protected_clause = (
            " and write_set.protected_roots also covers it ("
            + ", ".join(repr(pattern) for pattern in protected_covering)
            + "), but allowed_roots wins in write-set-check and authorize-write, "
            "so the path remains ordinary writable space"
            if protected_covering
            else ""
        )
        raise PipelineError(
            f"{rel!r} is the canonical workspace-level closure artifact path, but the "
            f"project descriptor's write_set.allowed_roots covers it ({allowed_list})"
            f"{protected_clause}. Closure profiles and degradation records are protected "
            "artifacts, so draft, approve, write-set-check and an issue-scoped exact-path "
            "grant can only enforce the same boundary when the canonical path is protected "
            "and not also allowed. Before Stage 3/7, remove every write_set.allowed_roots "
            "pattern covering \"specs/_closure/**\" and keep \"specs/_closure/**\" in "
            "write_set.protected_roots in the user-owned project descriptor; then rerun "
            "`ligature draft 3 closure-profile-drafting <target> --var cluster=<cluster> "
            "--var 'work_packages=[<approved plan ids>]'` and `ligature approve <target> "
            "--reviewer <human>`. No grant can cover this path while allowed_roots also "
            "names it, and the profile must not be promoted or hand-written.",
            next_action=protection_action,
        )
    if protected_covering:
        return
    raise PipelineError(
        f"{rel!r} is the canonical workspace-level closure artifact path, but the "
        "project descriptor declares no write_set.protected_roots pattern covering it. "
        "Closure profiles and degradation records are protected "
        "artifacts, so draft, approve, write-set-check and an issue-scoped exact-path "
        "grant can only enforce the same boundary when the canonical path is protected. "
        "Before Stage 3/7, add \"specs/_closure/**\" to write_set.protected_roots in "
        "the user-owned project descriptor and remove any overlapping allowed_roots "
        "entry (for example \"specs/_closure/**\"); then rerun `ligature draft 3 "
        "closure-profile-drafting <target> --var cluster=<cluster> --var "
        "'work_packages=[<approved plan ids>]'` and `ligature approve <target> "
        "--reviewer <human>`. No grant can cover this path until the descriptor "
        "declares it protected, and the profile must not be promoted or hand-written.",
        next_action=protection_action,
    )


def _require_draft_destination_write_scope(
    target: Path, workspace: Path, descriptor: dict
) -> None:
    """Require a draft destination to be in `allowed_roots` or to be a
    recognized, supported pipeline artifact destination.

    `draft` writes `<target>.draft`; checking only that the target is in a
    declared crate lets a misspelled path under that crate invoke a model
    before the eventual validator notices it cannot be promoted. Use the
    exact same glob matcher as `write-set-check`, with its precedence:
    `allowed_roots` permits first; a protected root is permitted only when
    the destination is one of this command's canonical artifact routes.
    Generic protected-write grants are intentionally not consumed here:
    this command has no issue-scoped grant contract, and a grant may not
    widen the write set or make an unsupported destination promotable.
    """
    workspace_root = workspace.resolve()
    try:
        rel = target.resolve().relative_to(workspace_root).as_posix()
    except (OSError, ValueError) as exc:
        raise PipelineError(
            f"draft target {target} cannot be resolved inside workspace {workspace} -- refusing"
        ) from exc

    write_set_data = descriptor.get("write_set")
    write_set_data = write_set_data if isinstance(write_set_data, dict) else {}
    allowed_roots = [
        pattern for pattern in (write_set_data.get("allowed_roots") or [])
        if isinstance(pattern, str)
    ]
    protected_roots = [
        pattern for pattern in (write_set_data.get("protected_roots") or [])
        if isinstance(pattern, str)
    ]
    if any(write_set._pattern_covers_path(pattern, rel) for pattern in allowed_roots):
        return

    protected = next(
        (pattern for pattern in protected_roots if write_set._pattern_covers_path(pattern, rel)),
        None,
    )
    if protected is not None:
        try:
            _select_draft_validate_fn(target, workspace, descriptor)
        except PipelineError as exc:
            raise PipelineError(
                f"draft target {rel!r} is inside protected_roots pattern {protected!r}, "
                "but is not a supported pipeline artifact destination; `draft` does not "
                "consume generic protected-write grants. Use a supported artifact path or "
                "the command that owns the sanctioned protected write"
            ) from exc
        return

    allowed = ", ".join(repr(pattern) for pattern in allowed_roots) or "(none)"
    raise PipelineError(
        f"draft target {rel!r} is outside every allowed_roots pattern ({allowed}) and is "
        "not a sanctioned protected-artifact destination -- refusing before prompt rendering; "
        "choose a supported artifact path or update the project write-set declaration"
    )


def _crate_for(target: Path, workspace: Path, descriptor: dict) -> dict | None:
    for crate in descriptor["crates"]:
        crate_root = (workspace / crate["crate_dir"]).resolve()
        try:
            target.resolve().relative_to(crate_root)
        except ValueError:
            continue
        return crate
    return None


def _specs_search_root_for(target: Path, workspace: Path, descriptor: dict) -> Path | None:
    crate = _crate_for(target, workspace, descriptor)
    return workspace / crate["specs_search_root"] if crate else None


def _require_target_in_workspace(target: Path, workspace: Path, descriptor: dict) -> None:
    """Draft/approve targets used to be accepted verbatim -- args.target
    with no check it belonged to the workspace or any declared crate at
    all (external review finding, medium severity). A path outside the
    project's own declared scope is refused outright, not just silently
    processed.

    Chainlink #20: conflict-resolution records are workspace-level, not
    crate-scoped (project_descriptor.conflict_dir_for's own docstring --
    plan.md §7's artifact_manifest worked example places
    specs/_conflicts/EC-004.json with no crate prefix). The crate-only
    check below would incorrectly refuse a legitimate conflict-resolution
    target in any project whose crate_dir isn't literally "." -- fixed by
    also accepting the one recognized workspace-level artifact location,
    not just crate membership.

    External review, medium severity: evidence/ (project_descriptor.
    evidence_dir_for) is the *other* workspace-level artifact type from
    #20 and was missing from this same fix -- with a real crate_dir like
    "crate_a", `pipeline.py draft` refused the canonical
    evidence/E-0001.json target outright, even though evidence records
    are meant to be staged via `draft` (Stage 0). Reproduced directly
    before fixing. Evidence is still never routed through `approve()`
    (see scripts/validate_evidence.py's own docstring for why), so this
    only needs to widen the *draft*-time in-bounds check, not
    `_select_validate_fn`'s dispatcher, which `cmd_draft` never calls.

    Chainlink #98: specs/_closure/ (validate_closure.closure_dir_for) is
    a THIRD workspace-level, not crate-scoped, artifact location --
    plan.md §4's own reason, repeated from #20's conflict-resolution
    case: a cluster spans crates by construction, so filing its closure
    profile or degradation record under one crate would misrepresent
    what closed. Unlike evidence, both artifact types here ARE routed
    through `approve()` (plan.md §7.2 lists closure-profile/degradation-
    record acceptance as a human checkpoint), so this also matters for
    `cmd_approve`, not only `cmd_draft`."""
    try:
        target.resolve().relative_to(workspace.resolve())
    except ValueError:
        raise PipelineError(f"target {target} is outside the workspace {workspace} -- refusing")
    if _crate_for(target, workspace, descriptor) is not None:
        return
    if target.resolve().parent == _conflict_dir_for(workspace):
        return
    if target.resolve().parent == _evidence_dir_for(workspace):
        return
    if target.resolve().parent == _closure_dir_for(workspace):
        return
    raise PipelineError(
        f"target {target} does not belong to any crate declared in the project "
        "descriptor, and is not a recognized workspace-level artifact location "
        "either -- refusing to draft/approve outside a declared scope"
    )


def _select_validate_fn(target: Path, workspace: Path, descriptor: dict):
    """Dispatch by the specs/_<kind>/ directory convention used throughout
    plan.md -- extensible to interaction/witness/etc. validators once M3/M4
    give them schemas; only boundary contracts exist to validate today.

    Raises for anything this dispatcher doesn't recognize -- a third review
    pass (2026-08-27) found the previous version returned SKIP_VALIDATION
    for *any* unmatched path, which converted "unknown artifact type" into
    a silent bypass: a boundary placed under a typo'd `_boundary/` (missing
    the trailing s) matched nothing, got SKIP_VALIDATION, and was approved
    with zero gating. Reproduced end to end. This dispatcher's job is to
    recognize known artifact types and refuse everything else outright --
    "no validator exists yet" must be a hard stop on the approval path, not
    a reason to let it through. When M3/M4 add real validators for other
    artifact types, they extend this if/elif chain; until then, this
    pipeline simply cannot approve those artifact types, which is correct.

    A FOURTH review pass (2026-08-30) found that "recognized" was still too
    loose: `"_boundaries" in target.parts` matches a `_boundaries` component
    ANYWHERE in the path, not the crate's actual declared layout --
    `crate_a/not_specs/_boundaries/x.json` and `crate_a/specs/nested/_boundaries/x.json`
    both matched and promoted successfully. Neither is flagged by G1b's own
    "flat" check either, since that only checks the file sits directly
    inside a directory literally named `_boundaries` -- it has no opinion
    on where `_boundaries` itself sits. Fixed by anchoring to the exact
    expected path: target.parent must equal <crate_dir>/specs/_boundaries,
    not merely contain that name somewhere upstream.

    A FIFTH review pass (2026-09-01) found this directory-anchoring check
    never looked at the target's own suffix: a schema-valid interaction or
    exemption approved as e.g. `_interactions/I-X-001.yaml` matched by
    directory alone, got a real validator, and was written straight
    through to a `.yaml` path -- despite every schema/docstring in this
    codebase documenting `*.json` as the canonical extension for all three
    artifact types. Reproduced end to end via `approve`. Fixed by refusing
    any non-.json target up front, before the directory match even runs.

    A SIXTH review pass (chainlink #31) added witness specs at
    <crate_dir>/specs/_witnesses/*.json: `specs/_witnesses/` was not a
    recognized artifact type at all, so a witness could never be
    promoted through `approve()`, and G20's own "warn now, block at
    promotion if unresolved" gate-table disposition had nothing on the
    promotion side to plug into. Unlike every other branch here, this
    one's validate_fn (gate_g20.validate_witness_for_approval) needs the
    WHOLE workspace, not just the one document being promoted -- G20's
    checks are inherently cross-witness the same way G9/G14/G18/G19 are,
    which none of this dispatcher's other validators have needed before.

    A SEVENTH addition (chainlink #98) wires in closure profiles and
    degradation records at specs/_closure/*.json -- workspace-level like
    conflict-resolution, for plan.md §4's same reason (a cluster spans
    crates by construction). Before this, hand-writing the file was the
    ONLY way either artifact type could exist at all: #94's pilot finding
    was exactly a hand-written, unreviewed degradation record releasing a
    cluster, because there was no sanctioned authoring path for #96/#97's
    provenance checks to ever see satisfied. The validator here is
    validate_closure.validate_data() -- G1a/G1b, schema-checked with
    `review` required, same as every other approve-time validator in this
    dispatcher. G17 cross-artifact consistency (profile vs. degradation
    record) is deliberately NOT re-checked here: it is inherently a
    two-artifact question, and this dispatcher's validators each judge
    one artifact in isolation -- `validate-closure` (over the whole
    workspace) and `gate-g14`/`load_degradation_records()` (at release
    time) already run it per-cluster and fail closed in both directions,
    so a transient inconsistency between two independent approvals (e.g.
    a profile approved before its degradation record) is caught there,
    the same way an undeclared degradation from any other source is."""
    if target.suffix != ".json":
        raise PipelineError(
            f"target {target} is not a .json file -- this pipeline only "
            "recognizes .json artifacts for boundary contracts, interactions, "
            "exemptions, protocol-debt records, bridges, conflict-resolution records, "
            "closure profiles, and degradation records"
        )
    # Chainlink #20: conflict-resolution records are workspace-level, not
    # crate-scoped -- checked before the crate-anchored block below, not
    # nested inside it, since a target here need not belong to any crate
    # at all (see _require_target_in_workspace's own note on the same gap).
    if target.resolve().parent == _conflict_dir_for(workspace):
        validator = load_conflict_resolution_validator()
        evidence_ids = valid_evidence_ids(_evidence_dir_for(workspace))
        return lambda path, data: validate_conflict_resolution_data(path, data, validator, evidence_ids)
    # Chainlink #98: closure profiles and degradation records are also
    # workspace-level, same reason and same position as conflict-
    # resolution above.
    if target.resolve().parent == _closure_dir_for(workspace):
        closure_validators = load_closure_validators()
        return lambda path, data: validate_closure_data(path, data, closure_validators)
    crate = _crate_for(target, workspace, descriptor)
    if crate is not None:
        resolved_parent = target.resolve().parent
        if resolved_parent == _boundary_dir_for(crate, workspace):
            validator = load_boundary_validator()
            specs_search_root = _specs_search_root_for(target, workspace, descriptor)
            return lambda path, data: validate_boundary_data(path, data, validator, specs_search_root)
        if resolved_parent == _interaction_dir_for(crate, workspace):
            validator = load_interaction_validator()
            crate_root = (workspace / crate["crate_dir"]).resolve()
            specs_search_root = _specs_search_root_for(target, workspace, descriptor)
            evidence_ids = valid_evidence_ids(_evidence_dir_for(workspace))
            interactions_by_id = load_interactions_by_id(_interaction_dir_for(crate, workspace), evidence_ids)
            valid_debt_interaction_ids = valid_interaction_ids_from_crate(
                crate_root, _protocol_debt_dir_for(crate, workspace), interactions_by_id
            )
            covering_boundary_edges = valid_boundary_edges_from_crate(
                crate_root, _boundary_dir_for(crate, workspace), specs_search_root, workspace
            )
            valid_exemption_interaction_ids = valid_exemption_interaction_ids_from_crate(
                crate_root, _exemption_dir_for(crate, workspace), interactions_by_id
            )
            return lambda path, data: validate_interaction_data(
                path, data, validator, valid_debt_interaction_ids, covering_boundary_edges,
                valid_exemption_interaction_ids, evidence_ids,
                workspace_root=workspace, descriptor=descriptor,
            )
        if resolved_parent == _exemption_dir_for(crate, workspace):
            validator = load_exemption_validator()
            interactions_by_id = load_interactions_by_id(
                _interaction_dir_for(crate, workspace), valid_evidence_ids(_evidence_dir_for(workspace))
            )
            return lambda path, data: validate_exemption_data(path, data, validator, interactions_by_id)
        if resolved_parent == _protocol_debt_dir_for(crate, workspace):
            validator = load_protocol_debt_validator()
            interactions_by_id = load_interactions_by_id(
                _interaction_dir_for(crate, workspace), valid_evidence_ids(_evidence_dir_for(workspace))
            )
            return lambda path, data: validate_protocol_debt_data(path, data, validator, interactions_by_id)
        if resolved_parent == _bridge_dir_for(crate, workspace):
            validator = load_bridge_validator()
            boundary_specs_search_root = _specs_search_root_for(target, workspace, descriptor)
            boundaries_by_id = load_boundaries_by_id(
                _boundary_dir_for(crate, workspace), boundary_specs_search_root, workspace
            )
            return lambda path, data: validate_bridge_data(path, data, validator, boundaries_by_id)
        if resolved_parent == _witness_dir_for(crate, workspace):
            # chainlink #31: unlike every branch above, this validate_fn
            # needs the WHOLE workspace, not just this one document --
            # G20's degeneracy checks (must-vary vs constant, cross-witness
            # fixture-family consistency) are inherently workspace-scoped,
            # the same way G9/G14/G18/G19 are and no other approve()-time
            # validator here has needed to be. workspace/descriptor are
            # already in scope in this function and simply close over them.
            validator = load_witness_validator()
            specs_search_root = _specs_search_root_for(target, workspace, descriptor)
            return lambda path, data: validate_witness_for_approval(
                path, data, validator, specs_search_root, workspace, descriptor
            )
        # An EIGHTH addition (chainlink #105): concept specs at
        # <crate_dir>/specs/<snake_case(concept)>.json. `draft 3
        # concept-to-code` could stage one and NOTHING could promote it:
        # `approve` refused with `no validator recognizes target`, and no
        # other verb covered it either. A staged `.draft` matches no
        # consumer's `*.json` glob, so the spec stayed invisible to every
        # gate that resolves ids or queries against it -- G2+ skipped each
        # `applies_to` it should have verified (reporting them
        # `unverifiable` at info severity instead), witness `approve` failed
        # closed on `no concept spec under the search root declares
        # concept ...`, and G18/G19/G20 had no reachable input. Same
        # ordering constraint as the draft dispatcher's own mirror of this
        # branch: this comes AFTER every underscore-prefixed directory
        # check above, so it cannot shadow one of them. The validator is
        # validate_concept_spec's, and the extended concept-spec schema now
        # carries this pipeline's own `review` block (docs/concept-to-
        # code-modifications.md gap #7) -- a human checkpoint, not a
        # mechanical rename, because a concept spec is the vocabulary every
        # later gate resolves against.
        specs_search_root = _specs_search_root_for(target, workspace, descriptor)
        if _is_concept_spec_location(target, specs_search_root):
            validator = load_concept_spec_validator()
            return lambda path, data: validate_concept_spec_data(path, data, validator)
    raise PipelineError(
        f"no validator recognizes target {target} -- this pipeline only "
        "validates boundary contracts at <crate_dir>/specs/_boundaries/*.json, "
        "interactions at <crate_dir>/specs/_interactions/*.json, exemptions "
        "at <crate_dir>/specs/_exemptions/*.json, protocol-debt records at "
        "<crate_dir>/specs/_protocol_debt/*.json, bridges at "
        "<crate_dir>/specs/_bridges/*.json, witnesses at "
        "<crate_dir>/specs/_witnesses/*.json, concept specs at "
        "<crate_dir>/specs/<snake_case(concept)>.json, conflict-resolution records "
        "at specs/_conflicts/*.json (workspace-level), and closure profiles / "
        "degradation records at specs/_closure/*.json (workspace-level) today. "
        "Evidence records at evidence/*.json (workspace-level) are a valid draft "
        "target but are never approved -- they carry no review block, so approve() "
        "cannot promote them; `ligature promote-evidence` is their promotion path. "
        "Refusing to draft/approve an artifact type or "
        "location it cannot mechanically gate, rather than silently skipping "
        "validation for it."
    )


def _is_concept_spec_location(target: Path, specs_search_root: Path | None) -> bool:
    """True when `target` sits where a concept spec may live: a `.json`
    file under the owning crate's declared `specs_search_root`, with no
    underscore-prefixed path component relative to it (chainlink #105).

    The same predicate both dispatchers use -- `draft` and `approve` must
    never disagree about which paths are concept specs, or a draft would
    be accepted at one path and refused at another. It is a function rather
    than an inline `is_underscore_artifact_path(target, root)` call because
    that helper resolves containment by `Path.relative_to`, which raises
    `ValueError` for a target that is under the crate but NOT under the
    declared search root -- a descriptor is free to declare a search root
    that does not contain its crate, and the draft path reached that
    combination as an unhandled traceback rather than the refusal below."""
    if specs_search_root is None:
        return False
    try:
        relative = target.resolve().relative_to(specs_search_root.resolve())
    except ValueError:
        return False
    return not any(part.startswith("_") for part in relative.parts)


def _select_draft_validate_fn(target: Path, workspace: Path, descriptor: dict):
    """Immediate Stage 0/3 feedback validator for a freshly generated
    draft -- plan.md §6.1: "the output ... is immediately run through
    G1a/G1b for fast local feedback." cmd_draft used to skip this
    entirely (external review, high severity: a generated evidence
    record missing the required `origin` block staged with return code
    0). A second review pass, also high severity, found the first fix's
    approach -- delegating to _select_validate_fn, the same dispatcher
    approve() uses -- was itself wrong: boundary/interaction/exemption/
    protocol-debt/conflict-resolution all require `review` at the schema's
    own top level (docs/*-schema.json), but a Stage 0/3 draft never has
    one yet (review_checkpoint.stage_draft() writes the model's raw
    output; review_checkpoint.approve() is the only thing that attaches
    `review`, after a human reviewer signs off). Reusing the approve-time
    validator meant *every* non-evidence draft failed immediate
    validation unconditionally, and also ran Stage-4-only cross-file
    gates (G2+, G15, G11, evidence/interaction cross-references) that
    plan.md §6.1 never asked for at draft time. Reproduced directly for
    boundary, interaction, and a resolved conflict-resolution draft
    before this fix.

    Each validate_<type>.py module now owns a dedicated
    validate_draft_data()/load_draft_validator() pair: schema validation
    with `review` treated as not-yet-required (schema_utils.
    make_validator_without_required, applied recursively so a nested
    if/then like conflict-resolution's status=="resolved" conditional is
    covered too), an explicit rejection of a model-supplied `review`
    block, and only the naming/shape (G1b) checks that need no cross-file
    context -- see each module's own validate_draft_data() docstring for
    exactly what it excludes and why. This dispatcher's location-matching
    logic (which directory belongs to which artifact type) intentionally
    mirrors _select_validate_fn's -- the two must never silently diverge
    on that -- but calls the draft-time validator, not the approve-time
    one.

    Chainlink #98 adds closure profiles and degradation records at
    specs/_closure/*.json, workspace-level like evidence and conflict-
    resolution above: validate_closure.validate_draft_data() already
    existed (schema with `review` not yet required, plus
    check_no_draft_review()'s rejection of a model-supplied `review`
    block) but was never reachable from either dispatcher, so hand-
    writing the target file directly was the only way to create either
    artifact type at all -- the exact gap #94's pilot finding named.

    Chainlink #105 reworked the concept-spec branch this dispatcher
    already had. It used to call a local one-off closure over
    `validator.iter_errors` whose only logic was a hard-coded "concept
    specs are not routed through approve()", because they were not. They
    are now: `approve` recognizes <crate_dir>/specs/<snake_case(concept)>.json
    and validates the approved form (required `review`, #105's gap #7), so
    the draft form and the approved form are two schemas in ONE module
    (`validate_concept_spec`) rather than one inline lambda here and an
    inline lambda in _select_validate_fn that could disagree about it.
    That branch also gained the G1b naming rule nothing enforced before --
    `<snake_case(concept)>.json`, the name concept-to-code itself resolves
    a concept at -- and it now shares _is_concept_spec_location() with the
    approve-time dispatcher instead of calling `is_underscore_artifact_path`
    inline, which is what turned a search root that does not contain its
    crate into a ValueError traceback."""
    if target.suffix != ".json":
        raise PipelineError(
            f"target {target} is not a .json file -- this pipeline only "
            "recognizes .json artifacts for boundary contracts, interactions, "
            "exemptions, protocol-debt records, bridges, evidence, concept specs, "
            "conflict-resolution records, closure profiles, and degradation records"
        )
    if target.resolve().parent == _evidence_dir_for(workspace):
        validator = load_evidence_validator()
        return lambda path, data: validate_evidence_data(path, data, validator)
    if target.resolve().parent == _conflict_dir_for(workspace):
        validator = load_conflict_resolution_draft_validator()
        return lambda path, data: validate_conflict_resolution_draft_data(path, data, validator)
    if target.resolve().parent == _closure_dir_for(workspace):
        closure_draft_validators = load_closure_validators(draft=True)
        return lambda path, data: validate_closure_draft_data(path, data, closure_draft_validators)
    crate = _crate_for(target, workspace, descriptor)
    if crate is not None:
        resolved_parent = target.resolve().parent
        if resolved_parent == _boundary_dir_for(crate, workspace):
            validator = load_boundary_draft_validator()
            return lambda path, data: validate_boundary_draft_data(path, data, validator)
        if resolved_parent == _interaction_dir_for(crate, workspace):
            validator = load_interaction_draft_validator()
            evidence_ids = valid_evidence_ids(_evidence_dir_for(workspace))
            return lambda path, data: validate_interaction_draft_data(
                path, data, validator, evidence_ids, workspace_root=workspace, descriptor=descriptor
            )
        if resolved_parent == _exemption_dir_for(crate, workspace):
            validator = load_exemption_draft_validator()
            return lambda path, data: validate_exemption_draft_data(path, data, validator)
        if resolved_parent == _protocol_debt_dir_for(crate, workspace):
            validator = load_protocol_debt_draft_validator()
            return lambda path, data: validate_protocol_debt_draft_data(path, data, validator)
        if resolved_parent == _bridge_dir_for(crate, workspace):
            validator = load_bridge_draft_validator()
            return lambda path, data: validate_bridge_draft_data(path, data, validator)
        if resolved_parent == _witness_dir_for(crate, workspace):
            validator = load_witness_draft_validator()
            return lambda path, data: validate_witness_draft_data(path, data, validator)
        # Concept specs live at <crate_dir>/specs/<snake_case(concept)>.json --
        # directly under specs/, NOT in a _-prefixed subdirectory. This branch
        # must come AFTER every underscore-prefixed directory check above so it
        # doesn't shadow them, and it shares _is_concept_spec_location() with
        # _select_validate_fn so the two dispatchers can never disagree about
        # which paths are concept specs. Validated against the extended concept
        # spec schema (vendor/concept-to-code/schemas/spec.schema.json + this
        # pipeline's own witness_required/id/review extensions, chainlink
        # #33/#40/#105) through validate_concept_spec.validate_draft_data(),
        # which is the same module the approve-time dispatcher validates
        # through -- a draft and its promoted form can no longer be judged by
        # two different implementations of "a valid concept spec".
        specs_search_root = _specs_search_root_for(target, workspace, descriptor)
        if _is_concept_spec_location(target, specs_search_root):
            validator = load_concept_spec_draft_validator()
            return lambda path, data: validate_concept_spec_draft_data(path, data, validator)
    raise PipelineError(
        f"no draft validator recognizes target {target} -- this pipeline only "
        "validates drafts for boundary contracts at <crate_dir>/specs/_boundaries/*.json, "
        "interactions at <crate_dir>/specs/_interactions/*.json, exemptions "
        "at <crate_dir>/specs/_exemptions/*.json, protocol-debt records at "
        "<crate_dir>/specs/_protocol_debt/*.json, bridges at "
        "<crate_dir>/specs/_bridges/*.json, witnesses at "
        "<crate_dir>/specs/_witnesses/*.json, concept specs at "
        "<crate_dir>/specs/<snake_case(concept)>.json under the owning crate's own "
        "crates[].specs_search_root, evidence at evidence/*.json "
        "(workspace-level), conflict-resolution records at specs/_conflicts/*.json "
        "(workspace-level), and closure profiles / degradation records at "
        "specs/_closure/*.json (workspace-level) today."
    )


def _select_pair_validate_fn(
    interaction_target: Path,
    protocol_debt_target: Path,
    workspace: Path,
    descriptor: dict,
):
    """Build the transaction validator for a new non-pairwise I + debt pair.

    Single-artifact validators intentionally consult only promoted sibling
    artifacts.  This callback is the explicit bootstrap path: it validates
    both drafts against a combined view containing the candidate interaction
    and candidate debt record, while still requiring each side's own full
    schema/naming/review gates.
    """
    interaction_crate = _crate_for(interaction_target, workspace, descriptor)
    debt_crate = _crate_for(protocol_debt_target, workspace, descriptor)
    if interaction_crate is None or debt_crate is None:
        raise PipelineError("paired approval targets must belong to declared crates")
    if interaction_crate["crate_dir"] != debt_crate["crate_dir"]:
        raise PipelineError("paired interaction and protocol-debt targets must belong to the same crate")

    interaction_dir = _interaction_dir_for(interaction_crate, workspace)
    debt_dir = _protocol_debt_dir_for(interaction_crate, workspace)
    if interaction_target.suffix != ".json" or interaction_target.resolve().parent != interaction_dir:
        raise PipelineError(
            f"paired approval interaction target must be exactly under {interaction_dir} as a .json file"
        )
    if protocol_debt_target.suffix != ".json" or protocol_debt_target.resolve().parent != debt_dir:
        raise PipelineError(
            f"paired approval protocol-debt target must be exactly under {debt_dir} as a .json file"
        )

    crate_root = (workspace / interaction_crate["crate_dir"]).resolve()
    specs_search_root = workspace / interaction_crate["specs_search_root"]
    interaction_validator = load_interaction_validator()
    debt_validator = load_protocol_debt_validator()

    def validate_pair(candidates: dict[Path, dict]) -> dict[Path, list]:
        candidate_interaction = candidates[interaction_target]
        candidate_debt = candidates[protocol_debt_target]

        interaction_id = candidate_interaction.get("interaction_id")
        debt_interaction_id = candidate_debt.get("interaction_id")
        if not (
            isinstance(interaction_id, str)
            and interaction_id == debt_interaction_id
            and interaction_target.stem == interaction_id
            and protocol_debt_target.stem == interaction_id
        ):
            raise ApprovalRefused(
                "paired approval requires the interaction and protocol-debt body IDs "
                "and filename stems to match; refusing to grant candidate G15 coverage"
            )

        evidence_ids = valid_evidence_ids(_evidence_dir_for(workspace))
        interactions_by_id = load_interactions_by_id(interaction_dir, evidence_ids)

        candidate_id = interaction_id
        if isinstance(candidate_id, str) and candidate_id in interactions_by_id.duplicate_ids:
            raise ApprovalRefused(
                f"interaction_id {candidate_id!r} has duplicate canonical candidates; refusing paired approval"
            )

        # If this is an update, replace the old promoted version in the
        # transaction view.  A new pair has no entry to replace.
        transaction_interactions = dict(interactions_by_id)
        if isinstance(candidate_id, str):
            transaction_interactions.pop(candidate_id, None)

        existing_coverage = valid_interaction_ids_from_crate(crate_root, debt_dir, interactions_by_id)
        interaction_coverage = set(existing_coverage)
        if isinstance(candidate_id, str):
            # The debt draft is validated below in the same transaction.  It
            # is safe to let G15 see this candidate ID here because the pair
            # is not committed unless the debt draft also passes.
            interaction_coverage.add(candidate_id)

        # R2 (chainlink #46): a non-pairwise interaction can independently
        # be boundary-required, so it needs the same coverage check any
        # other interaction does -- from the crate's EXISTING promoted
        # boundaries/exemptions, not from anything in this transaction.
        covering_boundary_edges = valid_boundary_edges_from_crate(
            crate_root, _boundary_dir_for(interaction_crate, workspace), specs_search_root, workspace
        )
        valid_exemption_interaction_ids = valid_exemption_interaction_ids_from_crate(
            crate_root, _exemption_dir_for(interaction_crate, workspace), interactions_by_id
        )

        interaction_findings = validate_interaction_data(
            interaction_target, candidate_interaction, interaction_validator, interaction_coverage,
            covering_boundary_edges, valid_exemption_interaction_ids, evidence_ids,
            workspace_root=workspace, descriptor=descriptor,
        )
        interaction_errors = [
            finding for finding in interaction_findings if getattr(finding, "severity", "error") == "error"
        ]

        debt_findings: list = []
        if not interaction_errors and isinstance(candidate_id, str):
            transaction_interactions[candidate_id] = candidate_interaction
            debt_findings = validate_protocol_debt_data(
                protocol_debt_target, candidate_debt, debt_validator, transaction_interactions
            )

        return {
            interaction_target: interaction_findings,
            protocol_debt_target: debt_findings,
        }

    return validate_pair


def _select_interaction_exemption_pair_validate_fn(
    interaction_target: Path,
    exemption_target: Path,
    workspace: Path,
    descriptor: dict,
):
    """Build the transaction validator for a new interaction + exemption
    pair -- chainlink #46's own bootstrap gap, mirrors
    _select_pair_validate_fn exactly (interaction + protocol-debt) but for
    R2's OTHER coverage source.

    External review, high severity: single-artifact approve() makes R2
    genuinely uncrossable for the exemption route -- an interaction can't
    be approved without an ALREADY-PROMOTED reviewed exemption covering
    it (R2), and an exemption can't be approved without the interaction
    it names ALREADY being a promoted, boundary-required interaction
    (its own G2 cross-reference, which only ever consults
    load_interactions_by_id's promoted lookup, never a draft). Neither
    can go first through approve() alone -- reproduced directly both
    orders before this fix. This callback validates both drafts against
    a combined view containing the candidate interaction and candidate
    exemption, the same bootstrap discipline _select_pair_validate_fn
    already established for non-pairwise interaction + protocol-debt."""
    interaction_crate = _crate_for(interaction_target, workspace, descriptor)
    exemption_crate = _crate_for(exemption_target, workspace, descriptor)
    if interaction_crate is None or exemption_crate is None:
        raise PipelineError("paired approval targets must belong to declared crates")
    if interaction_crate["crate_dir"] != exemption_crate["crate_dir"]:
        raise PipelineError("paired interaction and exemption targets must belong to the same crate")

    interaction_dir = _interaction_dir_for(interaction_crate, workspace)
    exemption_dir = _exemption_dir_for(interaction_crate, workspace)
    if interaction_target.suffix != ".json" or interaction_target.resolve().parent != interaction_dir:
        raise PipelineError(
            f"paired approval interaction target must be exactly under {interaction_dir} as a .json file"
        )
    if exemption_target.suffix != ".json" or exemption_target.resolve().parent != exemption_dir:
        raise PipelineError(
            f"paired approval exemption target must be exactly under {exemption_dir} as a .json file"
        )

    crate_root = (workspace / interaction_crate["crate_dir"]).resolve()
    specs_search_root = workspace / interaction_crate["specs_search_root"]
    debt_dir = _protocol_debt_dir_for(interaction_crate, workspace)
    interaction_validator = load_interaction_validator()
    exemption_validator = load_exemption_validator()

    def validate_pair(candidates: dict[Path, dict]) -> dict[Path, list]:
        candidate_interaction = candidates[interaction_target]
        candidate_exemption = candidates[exemption_target]

        interaction_id = candidate_interaction.get("interaction_id")
        exemption_interaction_id = candidate_exemption.get("interaction_id")
        if not (
            isinstance(interaction_id, str)
            and interaction_id == exemption_interaction_id
            and interaction_target.stem == interaction_id
            and exemption_target.stem == interaction_id
        ):
            raise ApprovalRefused(
                "paired approval requires the interaction and exemption body IDs "
                "and filename stems to match; refusing to grant candidate R2 coverage"
            )

        evidence_ids = valid_evidence_ids(_evidence_dir_for(workspace))
        interactions_by_id = load_interactions_by_id(interaction_dir, evidence_ids)

        candidate_id = interaction_id
        if isinstance(candidate_id, str) and candidate_id in interactions_by_id.duplicate_ids:
            raise ApprovalRefused(
                f"interaction_id {candidate_id!r} has duplicate canonical candidates; refusing paired approval"
            )

        # If this is an update, replace the old promoted version in the
        # transaction view.  A new pair has no entry to replace.
        transaction_interactions = dict(interactions_by_id)
        if isinstance(candidate_id, str):
            transaction_interactions.pop(candidate_id, None)

        # G15 coverage is unaffected by this transaction (no protocol-debt
        # record involved here) -- from the crate's existing promoted state.
        valid_debt_interaction_ids = valid_interaction_ids_from_crate(crate_root, debt_dir, interactions_by_id)
        # Boundary coverage is likewise unaffected -- a boundary contract
        # isn't part of this pairing.
        covering_boundary_edges = valid_boundary_edges_from_crate(
            crate_root, _boundary_dir_for(interaction_crate, workspace), specs_search_root, workspace
        )

        existing_exemption_coverage = valid_exemption_interaction_ids_from_crate(
            crate_root, exemption_dir, interactions_by_id
        )
        exemption_coverage = set(existing_exemption_coverage)
        if isinstance(candidate_id, str):
            # The exemption draft is validated below in the same
            # transaction.  It is safe to let R2 see this candidate ID
            # here because the pair is not committed unless the exemption
            # draft also passes.
            exemption_coverage.add(candidate_id)

        interaction_findings = validate_interaction_data(
            interaction_target, candidate_interaction, interaction_validator, valid_debt_interaction_ids,
            covering_boundary_edges, exemption_coverage, evidence_ids,
            workspace_root=workspace, descriptor=descriptor,
        )
        interaction_errors = [
            finding for finding in interaction_findings if getattr(finding, "severity", "error") == "error"
        ]

        exemption_findings: list = []
        if not interaction_errors and isinstance(candidate_id, str):
            transaction_interactions[candidate_id] = candidate_interaction
            exemption_findings = validate_exemption_data(
                exemption_target, candidate_exemption, exemption_validator, transaction_interactions
            )

        return {
            interaction_target: interaction_findings,
            exemption_target: exemption_findings,
        }

    return validate_pair


def _workspace_review_log(workspace: Path) -> Path:
    """Where `approve` records its audit entry (chainlink #82).

    review_checkpoint.REVIEW_LOG_DEFAULT is cwd-relative, so approving an
    artifact belonging to ANOTHER workspace wrote the approval entry into
    whatever repo the CLI happened to be invoked from -- while the new
    review-provenance guard on `accept-promotion` reads
    `<workspace>/ci/results/review_log.jsonl`. Without this, the
    sanctioned path and the guard would read two different logs and every
    legitimately approved artifact in an external workspace would be
    refused as unprovenanced. Workspace-scoped, matching
    generate_promotion_receipt.accept_promotion()'s own default (and the
    same cwd-relative-default lesson #45 already learned there)."""
    return review_checkpoint.review_log_path(workspace)


def cmd_approve(args: argparse.Namespace) -> int:
    descriptor = load_project_descriptor(args.descriptor, args.workspace)
    _require_target_in_workspace(args.target, args.workspace, descriptor)
    _require_closure_artifact_protected(args.target, args.workspace, descriptor)
    validate_fn = _select_validate_fn(args.target, args.workspace, descriptor)

    draft_path = draft_path_for(args.target)
    # Chainlink #102: promotion reads `<target>.draft`, so a missing draft
    # used to reach the operator as a raw FileNotFoundError traceback --
    # whether the draft was never staged, was consumed by the promotion
    # that created the target, or the record was hand-written to its target
    # path (the remediation gate g14 prints, chainlink #94/#97). The
    # preflight itself lives in review_checkpoint.require_staged_drafts(),
    # the one function every promotion path opens with, so this verb and the
    # two paired ones cannot word the same refusal differently; the fold
    # below is #83's documented PipelineError surface.
    try:
        result = checkpoint_approve(
            draft_path,
            args.target,
            reviewer=args.reviewer,
            reviewed_at=args.reviewed_at,
            review_log=_workspace_review_log(args.workspace),
            validate_fn=validate_fn,
        )
    except (ApprovalRefused, DraftNotStaged) as e:
        raise PipelineError(str(e))
    print(f"approved: {result.target_path} ({result.classification}) by {result.reviewer} at {result.reviewed_at}")
    return 0


def cmd_approve_pair(args: argparse.Namespace) -> int:
    descriptor = load_project_descriptor(args.descriptor, args.workspace)
    _require_target_in_workspace(args.interaction_target, args.workspace, descriptor)
    _require_target_in_workspace(args.protocol_debt_target, args.workspace, descriptor)
    validate_fn = _select_pair_validate_fn(
        args.interaction_target, args.protocol_debt_target, args.workspace, descriptor
    )

    targets = (args.interaction_target, args.protocol_debt_target)
    drafts = tuple(draft_path_for(target) for target in targets)
    try:
        results = checkpoint_approve_pair(
            drafts,
            targets,
            reviewer=args.reviewer,
            reviewed_at=args.reviewed_at,
            review_log=_workspace_review_log(args.workspace),
            validate_fn=validate_fn,
        )
    except (ApprovalRefused, DraftNotStaged) as e:
        raise PipelineError(str(e))
    for result in results:
        print(f"approved: {result.target_path} ({result.classification}) by {result.reviewer} at {result.reviewed_at}")
    return 0


def cmd_approve_exemption_pair(args: argparse.Namespace) -> int:
    descriptor = load_project_descriptor(args.descriptor, args.workspace)
    _require_target_in_workspace(args.interaction_target, args.workspace, descriptor)
    _require_target_in_workspace(args.exemption_target, args.workspace, descriptor)
    validate_fn = _select_interaction_exemption_pair_validate_fn(
        args.interaction_target, args.exemption_target, args.workspace, descriptor
    )

    targets = (args.interaction_target, args.exemption_target)
    drafts = tuple(draft_path_for(target) for target in targets)
    try:
        results = checkpoint_approve_pair(
            drafts,
            targets,
            reviewer=args.reviewer,
            reviewed_at=args.reviewed_at,
            review_log=_workspace_review_log(args.workspace),
            validate_fn=validate_fn,
        )
    except (ApprovalRefused, DraftNotStaged) as e:
        raise PipelineError(str(e))
    for result in results:
        print(f"approved: {result.target_path} ({result.classification}) by {result.reviewer} at {result.reviewed_at}")
    return 0


def _acceptance_artifact_targets(args: argparse.Namespace, workspace: Path) -> list[Path]:
    """The target paths one verify-stage/approve-stage run covers.

    Repeated `--artifact` is the explicit form. With none, every staged
    `*.draft` under `--stage-dir` (default: the workspace) is discovered,
    which is what makes a 42-artifact stage one auditable operation. Hidden
    directories (`.git`, `.chainlink`, `.ligature`) are never scanned.
    """
    targets: list[Path] = []
    for raw in args.artifact:
        candidate = Path(raw)
        candidate = candidate if candidate.is_absolute() else workspace / candidate
        if candidate.name.endswith(".draft"):
            candidate = candidate.with_name(candidate.name[: -len(".draft")])
        targets.append(candidate)
    if targets:
        return targets

    root = Path(args.stage_dir) if args.stage_dir else workspace
    root = root if root.is_absolute() else workspace / root
    discovered: list[Path] = []
    for draft in sorted(root.rglob("*.draft")):
        relative = draft.relative_to(root)
        if any(part.startswith(".") for part in relative.parts):
            continue
        discovered.append(draft.with_name(draft.name[: -len(".draft")]))
    if not discovered:
        raise PipelineError(
            f"no staged drafts under {root} and no --artifact given: verify-stage/approve-stage "
            "have nothing to check (stage a draft with `ligature draft` or name --artifact)"
        )
    return discovered


def _acceptance_gate_runner(workspace: Path, descriptor: dict):
    """A gate_runner for `acceptance_policy.verify_artifact`, reusing the
    existing gate implementations. A missing prerequisite is reported
    `not-applicable`, not turned into a pass or a crash."""

    def run(name: str) -> acceptance_policy.GateResult:
        if name == "g18":
            findings, discovered = gate_g18_workspace(workspace, descriptor)
            return acceptance_policy.GateResult(tuple(findings), discovered)
        if name == "g20":
            findings, discovered = gate_g20_workspace(workspace, descriptor)
            return acceptance_policy.GateResult(tuple(findings), discovered)
        if name == "g9":
            findings, discovered = gate_g9_workspace(workspace, descriptor)
            return acceptance_policy.GateResult(tuple(findings), discovered)
        if name == "r1-g16":
            report_dir = _callsite_report_dir_for(workspace)
            if not report_dir.is_dir():
                return acceptance_policy.GateResult(
                    not_applicable_reason=(
                        f"no C_static reports at {report_dir}; R1/G16 has no observation to "
                        "reconcile (run `ligature extract-c-static` first)"
                    )
                )
            interaction_dirs = {
                crate["crate_dir"]: _interaction_dir_for(crate, workspace)
                for crate in descriptor["crates"]
            }
            findings, _counts = gate_r1_g16_workspace(
                workspace,
                interaction_dirs,
                require_complete_reconciliation=(
                    (descriptor.get("interaction_policy") or {}).get(
                        "require_complete_reconciliation", False
                    )
                ),
            )
            return acceptance_policy.GateResult(tuple(findings), len(findings))
        raise PipelineError(
            f"unknown acceptance gate {name!r}: choose from g18, g20, g9, r1-g16"
        )

    return run


def _acceptance_policy_for(args: argparse.Namespace, workspace: Path, descriptor: dict):
    policy_path = Path(args.policy) if getattr(args, "policy", None) else None
    if policy_path is not None and not policy_path.is_absolute():
        policy_path = workspace / policy_path
    return acceptance_policy.load_policy(workspace, descriptor, policy_path=policy_path)


def _acceptance_record_summary(record: dict, path: Path) -> dict:
    return {
        "artifact": record["artifact"]["path"],
        "kind": record["artifact"]["kind"],
        "risk_tier": record["artifact"]["risk_tier"],
        "verification_id": record["verification_id"],
        "result": record["result"],
        "record_path": str(path),
        "checks": [
            {"name": check["name"], "status": check["status"], "detail": check["detail"]}
            for check in record["checks"]
        ],
        "deferred_checks": list(record["deferred_checks"]),
    }


def _finding_target_tokens(finding) -> tuple[str, ...]:
    tokens: list[str] = []
    for attribute in ("path", "subject"):
        value = getattr(finding, attribute, None)
        if isinstance(value, str) and value:
            tokens.append(value)
    return tuple(tokens)


def _normalize_target_token(raw: str) -> str:
    """One path spelling for finding/target comparison (chainlink #286).

    A finding's `path`/`subject` may be workspace-relative, absolute, carry a
    `./` prefix, repeat separators, use Windows separators, or name a
    directory with a trailing slash. Normalising both sides before comparing
    is what makes "does this finding name that artifact" a path question
    rather than a substring accident; symlinks are deliberately not resolved
    (the gate sees the spelling it sees, and resolving would need the
    workspace this helper does not have).
    """
    text = raw.strip().replace("\\", "/")
    parts = [part for part in text.split("/") if part and part != "."]
    return "/".join(parts)


def _token_names_target(token: str, target_norm: str) -> bool:
    """Whether one normalised finding token names one normalised target.

    A path-shaped token must equal the target or end with it (an absolute
    path naming the same file); a bare token is an id/stem (`one` or
    `one.json`) and matches the target's stem. A different directory with
    the same file name does NOT match, which is the substring/stem defect
    chainlink #286 closes.
    """
    if token == target_norm or token.endswith("/" + target_norm):
        return True
    return "/" not in token and Path(token).stem == Path(target_norm).stem


def _finding_matches_target(finding, target_rel: str, known_targets: tuple[str, ...]) -> bool:
    """Whether a gate finding belongs to this artifact, not another one.

    Chainlink #284: a batch used to fail every artifact for a finding about
    one of them. A finding that names this target (by normalised path, or by
    a bare stem such as a concept/boundary id) stays; one that names another
    artifact in the same invocation is scoped away; one that names nothing
    recognisable is treated as a workspace-wide finding and kept, which is
    the conservative choice. Chainlink #286: comparison is on normalised
    paths, so `one.json` is not a substring match for `xone.json` and a
    differently-rooted `crates/b/one.json` does not match `crates/a/one.json`.
    """
    tokens = tuple(
        normalized
        for token in _finding_target_tokens(finding)
        if (normalized := _normalize_target_token(token))
    )
    if not tokens:
        return True
    target = _normalize_target_token(target_rel)
    if any(_token_names_target(token, target) for token in tokens):
        return True
    for other in known_targets:
        other_norm = _normalize_target_token(other)
        if other_norm == target:
            continue
        if any(_token_names_target(token, other_norm) for token in tokens):
            return False
    return True


def _scoped_gate_runner(raw_runner, cache: dict, target_rel: str, known_targets: tuple[str, ...]):
    """A per-target view over one cached gate result.

    The workspace gates are expensive and their verdict does not depend on
    which artifact asked, so they run once per invocation; only the finding
    list is scoped to the target (chainlink #284).
    """

    def run(name: str):
        if name not in cache:
            cache[name] = raw_runner(name)
        outcome = cache[name]
        findings = tuple(
            finding
            for finding in (getattr(outcome, "findings", ()) or ())
            if _finding_matches_target(finding, target_rel, known_targets)
        )
        return acceptance_policy.GateResult(
            findings,
            getattr(outcome, "discovered", 0),
            getattr(outcome, "not_applicable_reason", None),
        )

    return run


def _verify_callsite_decisions_batch(
    args: argparse.Namespace,
    workspace: Path,
    descriptor: dict,
    policy,
    commit: str,
    ligature_hash: str | None,
) -> int:
    """`verify-stage stage-8a --decisions <file>` (chainlink #296).

    The proposed decisions file is the verified artifact: its resolved batch
    and the pre-write hashes of every affected C_static report go into the
    record's ``inputs.callsite_decisions`` manifest, so ``decide-callsites
    --issuer-kind verifier-agent`` can require exactly this batch and consume
    the record once. The optional ``--artifact`` is only an anchor (the
    decisions file itself is used when omitted); it does not change what the
    manifest authorizes.
    """
    if args.stage != callsite_decisions.CALLSITE_DECISION_STAGE:
        raise PipelineError(
            f"--decisions is only valid with stage {callsite_decisions.CALLSITE_DECISION_STAGE}; "
            f"got {args.stage!r} (chainlink #296)"
        )
    if args.risk_tier is not None and args.risk_tier != callsite_decisions.VERIFIER_AGENT_MAX_TIER:
        raise PipelineError(
            "a call-site decision batch is low-tier only; "
            f"--risk-tier {args.risk_tier!r} would widen the verifier lane (chainlink #296)"
        )
    raw_decisions = Path(args.decisions)
    decisions_path = raw_decisions if raw_decisions.is_absolute() else workspace / raw_decisions
    try:
        decisions_path.resolve().relative_to(workspace.resolve())
    except ValueError:
        raise PipelineError(
            f"decisions file {decisions_path} is outside the workspace {workspace} -- refusing"
        )

    try:
        proposals = callsite_decisions.load_decisions_file(decisions_path)
        current_reports = load_callsite_reports(workspace, require_decision_provenance=False)
        _resolved, batch = callsite_decisions.resolve_decision_batch(
            workspace, current_reports, proposals
        )
    except CallsiteDecisionError as exc:
        raise PipelineError(str(exc)) from exc

    if args.artifact:
        if len(args.artifact) != 1:
            raise PipelineError(
                "--decisions verifies one decision batch against one optional anchor artifact; "
                f"got {len(args.artifact)} --artifact values"
            )
        raw_target = Path(args.artifact[0])
        target = raw_target if raw_target.is_absolute() else workspace / raw_target
        try:
            anchor_data = json.loads(target.read_text())
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise PipelineError(
                f"--artifact {target} is not a readable C_static report: {exc}"
            ) from exc
        if (
            acceptance_policy.artifact_kind_for(target, anchor_data, workspace, descriptor)
            != callsite_decisions.CALLSITE_POLICY_KIND
        ):
            raise PipelineError(
                f"--artifact {target} is not a C_static report; a call-site decision batch can "
                f"only anchor on {callsite_decisions.CALLSITE_POLICY_KIND!r} (chainlink #296)"
            )
    else:
        target = decisions_path
    try:
        target.resolve().relative_to(workspace.resolve())
    except ValueError:
        raise PipelineError(f"target {target} is outside the workspace {workspace} -- refusing")

    def validator(_target: Path, _data: object) -> list:
        # The decisions file is the proposed artifact; re-read and resolve it
        # here so a file that changed between the manifest and the checks is a
        # failed check, not a silent pass.
        try:
            documents = callsite_decisions.load_decisions_file(decisions_path)
            reports_now = load_callsite_reports(workspace, require_decision_provenance=False)
            callsite_decisions.resolve_decision_batch(workspace, reports_now, documents)
            return []
        except (CallsiteDecisionError, OSError) as exc:
            return [CallsiteFinding("G-callsite", decisions_path, str(exc))]

    record = acceptance_policy.verify_artifact(
        workspace,
        stage=args.stage,
        target=target,
        draft=target,
        artifact_kind=callsite_decisions.CALLSITE_POLICY_KIND,
        risk_tier=callsite_decisions.VERIFIER_AGENT_MAX_TIER,
        validator=validator,
        descriptor=descriptor,
        descriptor_path=args.descriptor,
        author_identity=args.author,
        author_run_id=args.author_run,
        author_model=args.author_model,
        verifier_identity=args.verifier,
        verifier_run_id=args.verifier_run,
        verifier_model=args.verifier_model,
        source_commit_value=commit,
        ligature_version=adjudicator.PRODUCT_VERSION,
        ligature_content_hash=ligature_hash,
        policy=policy,
        gates=(),
        callsite_batch=batch,
    )
    path = acceptance_policy.write_verification_record(workspace, record)
    summary = _acceptance_record_summary(record, path)
    failures = (
        []
        if record["result"] == "pass"
        else [f"{target}: verification result is {record['result']}"]
    )
    if args.json:
        print(json.dumps(
            {"stage": args.stage, "records": [summary], "failures": failures},
            indent=2,
            sort_keys=True,
        ))
    else:
        print(
            f"verified: {summary['artifact']} ({summary['kind']}, {summary['risk_tier']}) "
            f"{summary['verification_id']} -> {summary['result']}"
        )
        for check in summary["checks"]:
            print(f"  - {check['name']}: {check['status']}")
        for failure in failures:
            print(f"FAIL: {failure}", file=sys.stderr)
    return 0 if not failures else 1


def cmd_verify_stage(args: argparse.Namespace) -> int:
    """`ligature verify-stage <stage> [--artifact PATH...]` (chainlink #283).

    Run the implemented acceptance checks over one staged artifact, or a
    whole stage of drafts, and write one deterministic verification record
    per artifact. The record is reusable evidence for `approve-stage`; it is
    not an approval, and it never names the author as the verifier.

    Chainlink #284: each artifact's risk tier comes from the signed policy
    (highest matching `artifact_risk_tiers` entry, else `default_risk_tier`);
    `--risk-tier` may restate or raise that tier but never lower it. Workspace
    gates run once per invocation and their findings are scoped to the target.
    """
    workspace = Path(args.workspace).resolve()
    descriptor = load_project_descriptor(args.descriptor, workspace)
    declared_verifiers = write_authorization.verifier_agents(descriptor)
    if args.verifier not in declared_verifiers:
        raise PipelineError(
            f"--verifier {args.verifier!r} is not declared in write_set.authorized_verifiers: "
            "verification records are made by a declared verifier-agent, not by an arbitrary "
            "identity (chainlink #283)"
        )
    try:
        policy = _acceptance_policy_for(args, workspace, descriptor)
    except AcceptanceError as exc:
        raise PipelineError(str(exc)) from exc

    if getattr(args, "decisions", None):
        return _verify_callsite_decisions_batch(
            args,
            workspace,
            descriptor,
            policy,
            acceptance_policy.source_commit(workspace, args.source_commit),
            adjudicator.identity_hash(),
        )

    targets = _acceptance_artifact_targets(args, workspace)
    raw_gate_runner = _acceptance_gate_runner(workspace, descriptor)
    gate_cache: dict = {}
    gates = tuple(args.gate) if args.gate else acceptance_policy.default_gates_for_stage(args.stage)
    reports = [
        (Path(raw) if Path(raw).is_absolute() else workspace / raw) for raw in args.report
    ]
    ligature_hash = adjudicator.identity_hash()
    commit = acceptance_policy.source_commit(workspace, args.source_commit)
    known_targets = tuple(
        acceptance_policy.workspace_rel(target, workspace) for target in targets
    )

    summaries: list[dict] = []
    failures: list[str] = []
    for target in targets:
        try:
            _require_target_in_workspace(target, workspace, descriptor)
        except PipelineError as exc:
            failures.append(str(exc))
            continue
        target_rel = acceptance_policy.workspace_rel(target, workspace)
        draft = draft_path_for(target)
        try:
            draft_data = json.loads(draft.read_text())
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            failures.append(f"{target}: cannot read staged draft {draft}: {exc}")
            continue
        try:
            kind = acceptance_policy.artifact_kind_for(target, draft_data, workspace, descriptor)
            risk_tier = acceptance_policy.resolve_risk_tier(policy, target_rel, args.risk_tier)
            validator = _select_validate_fn(target, workspace, descriptor)
            target_gates = list(gates)
            target_reports = list(reports)
            manifest_declaration = None
            if policy.stage_manifest is not None:
                manifest_declaration = acceptance_policy.stage_declaration_for(
                    policy.stage_manifest, args.stage, kind, target_rel
                )
                if manifest_declaration is None:
                    if not acceptance_policy.manifest_stage_declared(
                        policy.stage_manifest, args.stage
                    ):
                        raise AcceptanceError(
                            f"stage {args.stage!r} is not declared in the signed stage manifest "
                            f"({policy.stage_manifest_path}); an undeclared artifact is "
                            "human-required and cannot be agent-verified"
                        )
                    raise AcceptanceError(
                        f"{kind} at {target_rel!r} is not declared in stage {args.stage!r} of "
                        f"the signed stage manifest ({policy.stage_manifest_path}); an "
                        "undeclared artifact is human-required and cannot be agent-verified"
                    )
                role_problems = acceptance_policy.manifest_role_problems(
                    manifest_declaration,
                    descriptor,
                    author_identity=args.author,
                    author_run_id=args.author_run,
                    verifier_identity=args.verifier,
                    verifier_run_id=args.verifier_run,
                )
                if role_problems:
                    raise AcceptanceError("; ".join(item["message"] for item in role_problems))
                prerequisite_problems = acceptance_policy.manifest_prerequisite_problems(
                    workspace, manifest_declaration
                )
                if prerequisite_problems:
                    raise AcceptanceError("; ".join(item["message"] for item in prerequisite_problems))
                for check_name in manifest_declaration.get("required_checks") or []:
                    if check_name.startswith("gate:"):
                        gate_id = check_name[5:]
                        if gate_id not in target_gates:
                            target_gates.append(gate_id)
                for evidence in manifest_declaration.get("handoff_evidence") or []:
                    evidence_rel = evidence if isinstance(evidence, str) else str(evidence["path"])
                    evidence_path = workspace / evidence_rel
                    if evidence_path not in target_reports:
                        target_reports.append(evidence_path)
            record = acceptance_policy.verify_artifact(
                workspace,
                stage=args.stage,
                target=target,
                draft=draft,
                artifact_kind=kind,
                risk_tier=risk_tier,
                validator=validator,
                descriptor=descriptor,
                descriptor_path=args.descriptor,
                author_identity=args.author,
                author_run_id=args.author_run,
                author_model=args.author_model,
                verifier_identity=args.verifier,
                verifier_run_id=args.verifier_run,
                verifier_model=args.verifier_model,
                source_commit_value=commit,
                ligature_version=adjudicator.PRODUCT_VERSION,
                ligature_content_hash=ligature_hash,
                policy=policy,
                gates=tuple(target_gates),
                gate_runner=_scoped_gate_runner(
                    raw_gate_runner, gate_cache, target_rel, known_targets
                ),
                report_paths=target_reports,
            )
            manifest_check_problems: list[dict] = []
            if manifest_declaration is not None:
                manifest_check_problems = (
                    acceptance_policy.manifest_required_check_problems(
                        manifest_declaration, record
                    )
                )
            # Chainlink #298: write the verification record even when it does
            # not satisfy a manifest-required check. Dropping it left no
            # evidence on disk and lost the check result; the manifest
            # problems are reported alongside the record, and approve-stage
            # / check-stage still refuse the record.
            if manifest_check_problems and record["result"] == "pass":
                # Chainlink #299: a record that misses a manifest-required
                # check must not read `pass` to the consumers that trust the
                # result alone (grant reader, call-site lane, sampling).
                record["result"] = "fail"
                acceptance_policy.reseal_verification_record(record)
            path = acceptance_policy.write_verification_record(workspace, record)
        except (AcceptanceError, PipelineError) as exc:
            failures.append(f"{target}: {exc}")
            continue
        summaries.append(_acceptance_record_summary(record, path))
        if manifest_check_problems:
            failures.append(
                f"{target}: verification record {record.get('verification_id')} does not "
                "satisfy the signed stage manifest: "
                + "; ".join(item["message"] for item in manifest_check_problems)
            )
        if record["result"] != "pass":
            failures.append(f"{target}: verification result is {record['result']}")

    if args.json:
        print(json.dumps({"stage": args.stage, "records": summaries, "failures": failures}, indent=2, sort_keys=True))
    else:
        for summary in summaries:
            print(
                f"verified: {summary['artifact']} ({summary['kind']}, {summary['risk_tier']}) "
                f"{summary['verification_id']} -> {summary['result']}"
            )
            for check in summary["checks"]:
                print(f"  - {check['name']}: {check['status']}")
            if summary["deferred_checks"]:
                print(f"  deferred: {', '.join(summary['deferred_checks'])}")
        for failure in failures:
            print(f"FAIL: {failure}", file=sys.stderr)
    return 0 if not failures else 1


def _matching_verifications(
    records: list[dict],
    *,
    target_rel: str,
    artifact_sha256: str,
    artifact_kind: str,
    risk_tier: str,
    approver: str,
    approver_run: str | None,
    policy,
) -> list[dict]:
    """Records that match one approval on every non-OS dimension."""
    matches: list[dict] = []
    for record in records:
        artifact = record.get("artifact") or {}
        verifier = record.get("verifier") or {}
        author = record.get("author") or {}
        if artifact.get("path") != target_rel:
            continue
        if artifact.get("sha256") != artifact_sha256:
            continue
        if artifact.get("kind") != artifact_kind or artifact.get("risk_tier") != risk_tier:
            continue
        if record.get("result") != "pass":
            continue
        if verifier.get("identity") != approver:
            continue
        if approver_run is not None and verifier.get("run_id") != approver_run:
            continue
        if author.get("identity") == verifier.get("identity") or author.get("run_id") == verifier.get("run_id"):
            continue
        recorded_policy = record.get("policy") or {}
        if policy is None or recorded_policy.get("sha256") != policy.sha256:
            continue
        # Chainlink #293: the record must name the acceptance event it was
        # made under. Re-accepting identical bytes is a new event, so an old
        # record is stale even though its policy hash still matches.
        expected_event = getattr(policy, "event_hash", None)
        if expected_event is not None and recorded_policy.get("event_sha256") != expected_event:
            continue
        matches.append(record)
    return matches


def _find_verification(
    records: list[dict],
    *,
    target_rel: str,
    artifact_sha256: str,
    artifact_kind: str,
    risk_tier: str,
    approver: str,
    approver_run: str | None,
    policy,
    approver_os: dict | None = None,
    descriptor: dict | None = None,
    workspace: Path | None = None,
    registrations: list[dict] | None = None,
    registration_problems: list[str] | None = None,
) -> tuple[dict | None, acceptance_policy.SeparationFailure | None]:
    """The newest usable verification record, or the reason none is usable.

    The match is deliberately strict: current draft hash, current policy
    hash, same artifact kind/tier, same verifier identity/run, passing
    result, and an author that is not the verifier. Chainlink #287 filters
    the OS-separation rule *before* choosing the newest record, so a newer
    same-user record cannot shadow an older separated one; when nothing
    survives, the returned reason names that specific remedy. Chainlink #306:
    in the signed policy's registered-agent mode the declared-role
    registrations replace the OS-uid split and are filtered the same way.
    """
    candidates = _matching_verifications(
        records,
        target_rel=target_rel,
        artifact_sha256=artifact_sha256,
        artifact_kind=artifact_kind,
        risk_tier=risk_tier,
        approver=approver,
        approver_run=approver_run,
        policy=policy,
    )
    if not candidates:
        return None, None
    ordered = sorted(
        candidates,
        key=lambda item: (item.get("logged_at") or "", item.get("verification_id") or ""),
        reverse=True,
    )
    separated: list[dict] = []
    refusal: str | None = None
    registered_mode = (
        getattr(policy, "separation", acceptance_policy.SEPARATION_OS_USER)
        == acceptance_policy.SEPARATION_REGISTERED_AGENT
    )
    for record in ordered:
        if registered_mode:
            separation_error = acceptance_policy.registered_agent_separation_error(
                record.get("author") or {},
                record.get("verifier") or {},
                policy=policy,
                descriptor=descriptor,
                record_logged_at=record.get("logged_at"),
                workspace=workspace,
                registrations=registrations,
                registration_problems=registration_problems,
            )
        elif approver_os is not None:
            separation_error = acceptance_policy.os_separation_error(
                record.get("author") or {},
                record.get("verifier") or {},
                approver_os,
            )
        else:
            separation_error = None
        if separation_error is None:
            separated.append(record)
        elif refusal is None:
            # Newest-first order means the first refusal we retain is the one
            # a human most likely needs to act on.
            refusal = separation_error
    if not separated:
        return None, refusal
    # Chainlink #284: newest by the real recorded write timestamp, not by a
    # random verification id. `logged_at` is outside the deterministic body;
    # records written before the field existed get the file's mtime at read
    # time. The id is only a deterministic tie-break.
    return separated[0], None


def _sha256_matches(path: Path, expected_sha: str | None) -> bool:
    """Whether `path` exists and hashes to `expected_sha` (False otherwise)."""
    if expected_sha is None:
        return False
    try:
        return acceptance_policy.sha256_file(path) == expected_sha
    except OSError:
        return False


def _target_bytes_changed(target: Path, previous: bytes | None) -> bool:
    """Whether the target now differs from the bytes snapshotted before
    promotion. A target that still does not exist has not changed (a refusal
    before the write); one that cannot be read counts as changed, because the
    caller must report a partial state rather than claim nothing happened."""
    try:
        current = target.read_bytes()
    except FileNotFoundError:
        return previous is not None
    except OSError:
        return True
    return current != previous


def _restore_promoted_target(target: Path, previous: bytes | None) -> str | None:
    """Put the pre-promotion target back after a promotion wrote other bytes.

    Returns None on success, or a diagnostic when the restore itself failed
    (the caller must report that, not silently leave unvalidated content in
    place). A target that did not exist before is removed.
    """
    try:
        if previous is None:
            target.unlink(missing_ok=True)
        else:
            write_atomically(target, previous.decode("utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        return f"the target could not be restored to its pre-promotion bytes ({exc})"
    return None


def _revoke_failed_approval_grant(workspace: Path, grant, reason: str) -> str | None:
    """Withdraw a grant issued for an approval that will not be recorded.

    Chainlink #286: the old code swallowed a `WriteAuthorizationError` and
    let an `OSError` escape, so a failed withdrawal was either invisible or
    aborted the whole batch. Both are caught here; the returned diagnostic
    names the grant that is still active so the caller can report it (and a
    human can append the `grant-revoked` event by hand).
    """
    try:
        write_authorization.revoke_grant(workspace, grant, reason=reason)
    except (WriteAuthorizationError, OSError) as exc:
        return (
            f"grant {grant.grant_id} is still active: revoking it failed ({exc}); "
            "append a grant-revoked event for it or let it expire"
        )
    return None


def _verify_stage_command(
    *,
    stage: str,
    target_rel: str,
    approver: str,
    approver_run: str,
    policy_rel: str,
    risk_tier: str | None = None,
    author_placeholder: str = "<author-id>",
    author_run_placeholder: str = "<author-run>",
) -> str:
    command = (
        f"ligature verify-stage {shlex.quote(stage)} "
        f"--artifact {shlex.quote(target_rel)} --verifier {shlex.quote(approver)} "
        f"--verifier-run {shlex.quote(approver_run)} "
        f"--author {shlex.quote(author_placeholder)} "
        f"--author-run {shlex.quote(author_run_placeholder)} "
        "--policy " + shlex.quote(policy_rel)
    )
    if risk_tier:
        command += " --risk-tier " + shlex.quote(risk_tier)
    return command


def _registered_agent_pending_remedy(
    separation_error: acceptance_policy.SeparationFailure,
    *,
    stage: str,
    target_rel: str,
    approver: str,
    approver_run: str,
    policy_rel: str,
    risk_tier: str | None = None,
) -> tuple[str, str]:
    """The (reason, command) a pending step names for one registered-agent code.

    Each code gets its actual remedy instead of a generic register-agent or
    verify-stage command. Branch on the structured code/actor only, never on
    the prose.
    """
    code = separation_error.code
    actor = getattr(separation_error, "actor", None)
    if actor not in ("author", "verifier"):
        actor = None
    verify_command = _verify_stage_command(
        stage=stage,
        target_rel=target_rel,
        approver=approver,
        approver_run=approver_run,
        policy_rel=policy_rel,
        risk_tier=risk_tier,
    )
    if actor is not None:
        register_command = (
            f"ligature register-agent --role {actor} --identity <{actor}-id> "
            f"--run <{actor}-run>"
        )
    else:
        register_command = (
            "ligature register-agent --role <role> --identity <id> --run <run>"
        )
    human_command = (
        f"ligature approve {shlex.quote(target_rel)} --reviewer \"$REVIEWER\""
    )
    reason = str(separation_error)
    if code in (
        acceptance_policy.REG_AUTHOR_UNREGISTERED,
        acceptance_policy.REG_VERIFIER_UNREGISTERED,
        acceptance_policy.REG_AUTHOR_ROLE_MISMATCH,
        acceptance_policy.REG_VERIFIER_ROLE_MISMATCH,
        acceptance_policy.REG_AFTER_RECORD,
        acceptance_policy.REG_INVALID_TIMESTAMP,
    ):
        command = f"{register_command} && {verify_command}"
    elif code in (
        acceptance_policy.REG_IDENTITY_CONFLICT,
        acceptance_policy.REG_IDENTITIES_EQUAL,
        acceptance_policy.REG_RUNS_EQUAL,
    ):
        if code == acceptance_policy.REG_RUNS_EQUAL:
            distinct_verify = _verify_stage_command(
                stage=stage,
                target_rel=target_rel,
                approver=approver,
                approver_run=approver_run,
                policy_rel=policy_rel,
                risk_tier=risk_tier,
                author_run_placeholder="<distinct-author-run>",
            )
        elif code == acceptance_policy.REG_IDENTITIES_EQUAL:
            distinct_verify = _verify_stage_command(
                stage=stage,
                target_rel=target_rel,
                approver=approver,
                approver_run=approver_run,
                policy_rel=policy_rel,
                risk_tier=risk_tier,
                author_placeholder="<distinct-author-id>",
            )
        else:
            distinct_verify = _verify_stage_command(
                stage=stage,
                target_rel=target_rel,
                approver=approver,
                approver_run=approver_run,
                policy_rel=policy_rel,
                risk_tier=risk_tier,
                author_placeholder="<distinct-author-id>",
                author_run_placeholder="<distinct-author-run>",
            )
        command = distinct_verify
    elif code == acceptance_policy.REG_AUTHOR_HUMAN:
        command = human_command
        reason += (
            "; choose a different author identity (not the human reviewer) "
            "or use the human lane"
        )
    elif code in (
        acceptance_policy.REG_VERIFIER_HUMAN,
        acceptance_policy.REG_VERIFIER_UNDECLARED,
    ):
        command = human_command
        reason += (
            "; edit the descriptor/policy to declare a distinct verifier or "
            "use the human lane"
        )
    elif code == acceptance_policy.REG_RECORD_MALFORMED:
        command = verify_command
    elif code == acceptance_policy.REG_LEDGER_PROBLEM:
        reason += (
            f"; inspect and repair {acceptance_policy.AGENT_REGISTRATIONS_REL} "
            "using `ligature doctor acceptance`, then re-run `ligature verify-stage`"
        )
        command = "ligature doctor acceptance"
    else:
        # A future registered-agent-* code must never abort the whole
        # approve-stage batch, but the generic re-verify fallback must still
        # name the raw code so an unmapped refusal is diagnosable instead of
        # silently looping on a verify-stage command. Tests assert the explicit
        # code list above covers every registered-agent refusal code.
        reason = (
            f"{reason} (unmapped registered-agent refusal code {code!r}; "
            "no specific remedy is known, so re-verify and inspect the refusal)"
        )
        command = verify_command
    return reason, command


def cmd_approve_stage(args: argparse.Namespace) -> int:
    """`ligature approve-stage <stage> --issue N ...` (chainlink #283).

    The policy engine. It approves a verifier-agent-eligible artifact only
    when a passing verification record from a different identity/run and the
    current signed policy exist, then promotes it through the ordinary
    `review_checkpoint.approve()` validator path and records the approval.
    Chainlink #292: `auto-on-mechanical-pass` artifacts additionally require
    every implemented check to have passed (no deferred check claimed as
    passed). Human-required artifacts become pending-human records with a
    DRY=1 script; the batch continues, so one exception never stalls
    independent work.
    """
    workspace = Path(args.workspace).resolve()
    descriptor = load_project_descriptor(args.descriptor, workspace)
    if args.issue < 1:
        raise PipelineError("--issue must be a positive integer")
    if args.approver not in write_authorization.verifier_agents(descriptor):
        raise PipelineError(
            f"--approver {args.approver!r} is not declared in write_set.authorized_verifiers: "
            "only a declared verifier-agent may approve under policy (chainlink #283)"
        )
    try:
        policy = _acceptance_policy_for(args, workspace, descriptor)
        records, problems = acceptance_policy.read_verification_records(workspace)
    except AcceptanceError as exc:
        raise PipelineError(str(exc)) from exc
    if problems:
        raise PipelineError(
            "the verification directory contains unusable records, so no approval can rely on it:\n"
            + "\n".join(f"  - {problem}" for problem in problems)
        )
    approver_os = acceptance_policy.current_os_identity()
    registrations = None
    registration_problems = None
    if (
        getattr(policy, "separation", acceptance_policy.SEPARATION_OS_USER)
        == acceptance_policy.SEPARATION_REGISTERED_AGENT
    ):
        registrations, registration_problems = acceptance_policy.read_agent_registrations(
            workspace
        )
        if registration_problems:
            raise PipelineError(
                "the agent registration ledger contains unusable rows, so no registered-agent "
                "approval can rely on it:\n"
                + "\n".join(f"  - {problem}" for problem in registration_problems)
            )
    targets = _acceptance_artifact_targets(args, workspace)

    results: list[dict] = []
    failures = 0
    pending = 0
    sampling_ledger = None
    spot_check_ledger = None
    for target in targets:
        try:
            _require_target_in_workspace(target, workspace, descriptor)
            target_rel = acceptance_policy.workspace_rel(target, workspace)
            draft = draft_path_for(target)
            draft_data = json.loads(draft.read_text())
            kind = acceptance_policy.artifact_kind_for(target, draft_data, workspace, descriptor)
            risk_tier = acceptance_policy.resolve_risk_tier(policy, target_rel, args.risk_tier)
        except (
            PipelineError,
            OSError,
            json.JSONDecodeError,
            UnicodeDecodeError,
            AcceptanceError,
        ) as exc:
            failures += 1
            results.append({"artifact": str(target), "stage": args.stage, "status": "failed", "reason": str(exc)})
            continue
        common = {"artifact": target_rel, "stage": args.stage}

        authority, manifest_reasons = acceptance_policy.effective_policy_authority(
            policy,
            args.stage,
            kind,
            risk_tier,
            target_rel,
            lane=acceptance_policy.Lane.ARTIFACT_APPROVAL,
            descriptor=descriptor,
        )
        draft_sha = acceptance_policy.sha256_file(draft)
        manifest_declaration = None
        manifest_blocking: list[dict] = []
        if authority in (
            acceptance_policy.AUTHORITY_VERIFIER,
            acceptance_policy.AUTHORITY_AUTO,
        ) and policy.stage_manifest is not None:
            manifest_declaration = acceptance_policy.stage_declaration_for(
                policy.stage_manifest, args.stage, kind, target_rel
            )
            if manifest_declaration is None:
                authority = acceptance_policy.AUTHORITY_HUMAN
                manifest_reasons = [
                    {
                        "code": "manifest-undeclared",
                        "message": (
                            f"{kind} at {target_rel!r} is not declared in stage {args.stage!r} "
                            "of the signed stage manifest; an undeclared artifact is "
                            "human-required"
                        ),
                    }
                ]
            else:
                manifest_blocking.extend(
                    acceptance_policy.manifest_role_problems(
                        manifest_declaration,
                        descriptor,
                        approver_identity=args.approver,
                        approver_run_id=args.approver_run,
                    )
                )
                manifest_blocking.extend(
                    acceptance_policy.manifest_prerequisite_problems(
                        workspace, manifest_declaration
                    )
                )
        if authority not in (
            acceptance_policy.AUTHORITY_VERIFIER,
            acceptance_policy.AUTHORITY_AUTO,
        ) or manifest_blocking:
            pending += 1
            if manifest_blocking:
                reason = (
                    "approval blocked by the signed stage manifest: "
                    + "; ".join(item["message"] for item in manifest_blocking)
                )
                reason_code = manifest_blocking[0]["code"]
            else:
                reason = (
                    manifest_reasons[0]["message"]
                    if manifest_reasons
                    else f"{kind} at {risk_tier} risk is human-required under "
                    f"{policy.rel_path or 'the default policy'}: {authority}"
                )
                reason_code = manifest_reasons[0]["code"] if manifest_reasons else None
            command = (
                f"ligature approve {shlex.quote(target_rel)} --reviewer \"$REVIEWER\""
            )
            record_path, script_path = acceptance_policy.write_pending_step(
                workspace,
                stage=args.stage,
                artifact_path=target_rel,
                artifact_sha256=draft_sha,
                reason=reason,
                command=command,
                policy=policy,
            )
            pending_result = {
                **common,
                "kind": kind,
                "risk_tier": risk_tier,
                "status": "pending-human",
                "reason": reason,
                "pending_record": str(record_path),
                "script": str(script_path),
            }
            if reason_code:
                pending_result["reason_code"] = reason_code
            results.append(pending_result)
            continue

        record, separation_error = _find_verification(
            records,
            target_rel=target_rel,
            artifact_sha256=draft_sha,
            artifact_kind=kind,
            risk_tier=risk_tier,
            approver=args.approver,
            approver_run=args.approver_run,
            policy=policy,
            approver_os=approver_os,
            descriptor=descriptor,
            workspace=workspace,
            registrations=registrations,
            registration_problems=registration_problems,
        )
        if record is None and separation_error is not None:
            # Chainlink #287/#288: the rejected candidates are otherwise
            # valid; the specific reason (legacy record, same OS user, wrong
            # approving user) is the remedy the human needs. Branch on the
            # structured code, never on the prose: `doctor --strict` only
            # reports a same-user deployment, it does not fix it.
            pending += 1
            code = separation_error.code
            reason = str(separation_error)
            if code.startswith("registered-agent-"):
                reason, command = _registered_agent_pending_remedy(
                    separation_error,
                    stage=args.stage,
                    target_rel=target_rel,
                    approver=args.approver,
                    approver_run=args.approver_run,
                    policy_rel=policy.rel_path or acceptance_policy.DEFAULT_POLICY_REL,
                    risk_tier=args.risk_tier,
                )
            elif code == acceptance_policy.SEPARATION_WRONG_APPROVER:
                command = (
                    f"ligature approve-stage {shlex.quote(args.stage)} "
                    f"--issue {args.issue} --artifact {shlex.quote(target_rel)} "
                    f"--approver {shlex.quote(args.approver)} "
                    f"--approver-run {shlex.quote(args.approver_run)} "
                    "--policy "
                    + shlex.quote(policy.rel_path or acceptance_policy.DEFAULT_POLICY_REL)
                )
                if args.risk_tier:
                    command += " --risk-tier " + shlex.quote(args.risk_tier)
                # Re-running this exact command as the current user refuses
                # again. Say so up front: the human must become the verifier's
                # OS user, which no flag can do from here.
                reason = (
                    "switch to the verification record's verifier OS user before running "
                    f"this step: {separation_error}"
                )
            else:
                # legacy/same-user: re-verify as the intended verifier OS
                # user. For same-user the human must run verify-stage under a
                # different account from the author; doctor only reports it.
                command = (
                    f"ligature verify-stage {shlex.quote(args.stage)} "
                    f"--artifact {shlex.quote(target_rel)} --verifier {shlex.quote(args.approver)} "
                    f"--verifier-run {shlex.quote(args.approver_run)} "
                    "--author <author-id> --author-run <author-run> "
                    "--policy " + shlex.quote(policy.rel_path or acceptance_policy.DEFAULT_POLICY_REL)
                )
                if args.risk_tier:
                    command += " --risk-tier " + shlex.quote(args.risk_tier)
            record_path, script_path = acceptance_policy.write_pending_step(
                workspace,
                stage=args.stage,
                artifact_path=target_rel,
                artifact_sha256=draft_sha,
                reason=reason,
                command=command,
                policy=policy,
            )
            results.append(
                {
                    **common,
                    "kind": kind,
                    "risk_tier": risk_tier,
                    "status": "pending-human",
                    "reason": reason,
                    "reason_code": code,
                    "pending_record": str(record_path),
                    "script": str(script_path),
                }
            )
            continue
        if record is None:
            pending += 1
            reason = (
                "no valid verification record for this artifact and approver: the draft hash, "
                "verifier identity/run, passing result and current policy hash must all match, "
                "and the author must be a different identity/run"
            )
            command = (
                f"ligature verify-stage {shlex.quote(args.stage)} "
                f"--artifact {shlex.quote(target_rel)} --verifier {shlex.quote(args.approver)} "
                f"--verifier-run {shlex.quote(args.approver_run)} "
                "--author <author-id> --author-run <author-run> "
                "--policy " + shlex.quote(policy.rel_path or acceptance_policy.DEFAULT_POLICY_REL)
            )
            record_path, script_path = acceptance_policy.write_pending_step(
                workspace,
                stage=args.stage,
                artifact_path=target_rel,
                artifact_sha256=draft_sha,
                reason=reason,
                command=command,
                policy=policy,
            )
            results.append(
                {
                    **common,
                    "kind": kind,
                    "risk_tier": risk_tier,
                    "status": "pending-human",
                    "reason": reason,
                    "pending_record": str(record_path),
                    "script": str(script_path),
                }
            )
            continue

        if manifest_declaration is not None:
            record_problems = acceptance_policy.manifest_record_problems(
                manifest_declaration, descriptor, record
            )
            if record_problems:
                pending += 1
                reason = (
                    "verification record does not satisfy the signed stage manifest: "
                    + "; ".join(item["message"] for item in record_problems)
                )
                command = (
                    f"ligature verify-stage {shlex.quote(args.stage)} "
                    f"--artifact {shlex.quote(target_rel)} --verifier {shlex.quote(args.approver)} "
                    f"--verifier-run {shlex.quote(args.approver_run)} "
                    "--author <author-id> --author-run <author-run> "
                    "--policy " + shlex.quote(policy.rel_path or acceptance_policy.DEFAULT_POLICY_REL)
                )
                record_path, script_path = acceptance_policy.write_pending_step(
                    workspace,
                    stage=args.stage,
                    artifact_path=target_rel,
                    artifact_sha256=draft_sha,
                    reason=reason,
                    command=command,
                    policy=policy,
                    verification_id=record["verification_id"],
                )
                results.append(
                    {
                        **common,
                        "kind": kind,
                        "risk_tier": risk_tier,
                        "status": "pending-human",
                        "reason": reason,
                        "reason_code": record_problems[0]["code"],
                        "pending_record": str(record_path),
                        "script": str(script_path),
                    }
                )
                continue

        # Chainlink #292: `auto-on-mechanical-pass` is stricter than a
        # verifier approval. The record must show every implemented check
        # passed (a not-applicable gate is not a pass) and no deferred check
        # recorded as passed. The one-shot grant and the identity/run/OS
        # separation above still apply.
        if authority == acceptance_policy.AUTHORITY_AUTO:
            mechanical_problem = acceptance_policy.mechanical_pass_problem(record)
            if mechanical_problem is not None:
                pending += 1
                reason = (
                    f"{kind} at {risk_tier} risk is auto-on-mechanical-pass, but verification "
                    f"{record['verification_id']} is not a clean mechanical pass: "
                    f"{mechanical_problem}"
                )
                command = (
                    f"ligature verify-stage {shlex.quote(args.stage)} "
                    f"--artifact {shlex.quote(target_rel)} --verifier {shlex.quote(args.approver)} "
                    f"--verifier-run {shlex.quote(args.approver_run)} "
                    "--author <author-id> --author-run <author-run> "
                    "--policy " + shlex.quote(policy.rel_path or acceptance_policy.DEFAULT_POLICY_REL)
                )
                if args.risk_tier:
                    command += " --risk-tier " + shlex.quote(args.risk_tier)
                record_path, script_path = acceptance_policy.write_pending_step(
                    workspace,
                    stage=args.stage,
                    artifact_path=target_rel,
                    artifact_sha256=draft_sha,
                    reason=reason,
                    command=command,
                    policy=policy,
                    verification_id=record["verification_id"],
                )
                results.append(
                    {
                        **common,
                        "kind": kind,
                        "risk_tier": risk_tier,
                        "status": "pending-human",
                        "reason": reason,
                        "pending_record": str(record_path),
                        "script": str(script_path),
                    }
                )
                continue

        # Chainlink #293: commit-reveal sampling replaces the old
        # `sha256(verification_id, policy_sha256)` selector. A candidate has
        # no sampling authority until a human-sealed batch is closed, and the
        # selection is HMAC-SHA256 over the revealed batch secret, so an agent
        # cannot grind a draft or a verifier-run id to avoid the sample.
        sampling_status = "not-covered"
        sampling_batch = None
        sampling_active = bool(
            policy.signed and not policy.revoked and policy.spot_check_rate > 0
        )
        if sampling_active:
            try:
                if sampling_ledger is None:
                    sampling_ledger = acceptance_policy.read_sampling_events(
                        workspace, descriptor
                    )
                sampling_status, sampling_batch = acceptance_policy.sampling_decision_for(
                    workspace,
                    descriptor,
                    verification_id=record["verification_id"],
                    verification_sha256=record["record_sha256"],
                    artifact_path=record["artifact"]["path"],
                    artifact_sha256=draft_sha,
                    policy_path=policy.rel_path or "",
                    policy_sha256=policy.sha256 or "",
                    policy_event_sha256=policy.event_hash or "",
                    _loaded=sampling_ledger,
                )
            except AcceptanceError as exc:
                failures += 1
                results.append(
                    {
                        **common,
                        "kind": kind,
                        "risk_tier": risk_tier,
                        "status": "failed",
                        "reason": str(exc),
                    }
                )
                continue
        if sampling_active and sampling_status in ("not-covered", "pending"):
            pending += 1
            if sampling_status == "pending":
                reason = (
                    f"approval {record['verification_id']} is a candidate in sampling batch "
                    f"{sampling_batch['batch_id']} but the batch is not closed yet; "
                    "no candidate has sampling authority before the signed secret reveal"
                )
            else:
                reason = (
                    f"approval {record['verification_id']} is not covered by any closed "
                    "commit-reveal sampling batch under "
                    f"{policy.rel_path} (spot_check_rate {policy.spot_check_rate:g}); a human "
                    "must open, seal and close a batch with `ligature spot-check-batch` before "
                    "this approval can proceed"
                )
            record_path, script_path = acceptance_policy.write_pending_step(
                workspace,
                stage=args.stage,
                artifact_path=target_rel,
                artifact_sha256=draft_sha,
                reason=reason,
                command="ligature spot-check-batch --help",
                policy=policy,
                verification_id=record["verification_id"],
            )
            results.append(
                {
                    **common,
                    "kind": kind,
                    "risk_tier": risk_tier,
                    "status": "pending-human",
                    "reason": reason,
                    "spot_check": "pending",
                    "pending_record": str(record_path),
                    "script": str(script_path),
                }
            )
            continue
        if sampling_status == "selected":
            try:
                if spot_check_ledger is None:
                    spot_check_ledger = acceptance_policy.read_spot_checks(
                        workspace, descriptor
                    )
                spot = acceptance_policy.spot_check_decision_for(
                    workspace,
                    descriptor,
                    verification_id=record["verification_id"],
                    verification_sha256=record["record_sha256"],
                    policy_sha256=policy.sha256 or "",
                    policy_event_sha256=policy.event_hash or "",
                    artifact_sha256=draft_sha,
                    sampling_batch_id=sampling_batch["batch_id"],
                    sampling_commitment=sampling_batch["commitment"],
                    _loaded=spot_check_ledger,
                )
            except AcceptanceError as exc:
                # A corrupt spot-check ledger fails closed; it never reads as
                # "not sampled" and approves the artifact.
                failures += 1
                results.append(
                    {
                        **common,
                        "kind": kind,
                        "risk_tier": risk_tier,
                        "status": "failed",
                        "reason": str(exc),
                    }
                )
                continue
            spot_decision = spot.get("decision") if spot else None
            if spot_decision != "confirm":
                pending += 1
                if spot_decision == "reject":
                    reason = (
                        f"a signed human spot-check rejected approval "
                        f"{record['verification_id']} under {policy.rel_path}; the rejection is "
                        "terminal, the policy's approvals and grants are listed for re-review, "
                        "and this artifact is not approved -- a fresh verification and sampling "
                        "batch (or human adjudication) is required"
                    )
                    # Chainlink #297/#293: a rejection is terminal, so never
                    # emit the `--decision confirm` remedy record_spot_check
                    # would refuse. Point at fresh evidence instead.
                    command = (
                        f"ligature verify-stage {shlex.quote(args.stage)} "
                        f"--artifact {shlex.quote(target_rel)} --verifier "
                        f"{shlex.quote(args.approver)} --verifier-run "
                        f"{shlex.quote(args.approver_run)} --author <author-id> "
                        "--author-run <author-run> --policy "
                        + shlex.quote(policy.rel_path or acceptance_policy.DEFAULT_POLICY_REL)
                    )
                else:
                    reason = (
                        f"approval {record['verification_id']} was selected by sampling batch "
                        f"{sampling_batch['batch_id']} under {policy.rel_path} "
                        f"(spot_check_rate {policy.spot_check_rate:g}); a signed human confirm or "
                        "reject is required before approval"
                    )
                    command = (
                        "ligature spot-check-approval "
                        f"--verification-id {shlex.quote(record['verification_id'])} "
                        f"--batch-id {shlex.quote(sampling_batch['batch_id'])} "
                        '--decision confirm --reviewer "$REVIEWER" '
                        '--signing-key "$POLICY_SIGNING_KEY" '
                        '--allowed-signers "$POLICY_ALLOWED_SIGNERS"'
                    )
                record_path, script_path = acceptance_policy.write_pending_step(
                    workspace,
                    stage=args.stage,
                    artifact_path=target_rel,
                    artifact_sha256=draft_sha,
                    reason=reason,
                    command=command,
                    policy=policy,
                    verification_id=record["verification_id"],
                )
                results.append(
                    {
                        **common,
                        "kind": kind,
                        "risk_tier": risk_tier,
                        "status": "pending-human",
                        "reason": reason,
                        "spot_check": spot_decision or "pending",
                        "pending_record": str(record_path),
                        "script": str(script_path),
                    }
                )
                continue

        # Chainlink #284, F2: validate the draft and re-check both hashes
        # BEFORE a grant is issued. A refusal must leave no active grant, so
        # the capability is only minted once the approval will proceed.
        # Chainlink #286: this try covers ONLY the pre-promotion work. The
        # promotion has its own try below, because `review_checkpoint.approve()`
        # writes the target and deletes the draft BEFORE appending the review
        # log -- an OSError after that write is a partial state, not a refusal.
        reviewed_at = args.reviewed_at or datetime.now(timezone.utc).date().isoformat()
        reviewer = f"verifier-agent:{args.approver}"
        grant: write_authorization.Grant | None = None
        approval_row: dict | None = None
        expected_sha: str | None = None
        try:
            validator = _select_validate_fn(target, workspace, descriptor)
            candidate = json.loads(draft.read_text())
            candidate["review"] = {"reviewer": reviewer, "reviewed_at": reviewed_at}
            pre_findings = validator(target, candidate)
            pre_errors = [
                finding
                for finding in pre_findings
                if getattr(finding, "severity", "error") == "error"
            ]
            if pre_errors:
                raise AcceptanceError(
                    f"{draft} fails validation, refusing to promote to {target}:\n"
                    + "\n".join(f"  - {finding}" for finding in pre_errors)
                )
            # Re-check the exact draft and policy the verification record
            # pinned. `_find_verification` matched the hash it was given; this
            # closes the window between that read and the grant, and the
            # approval row below is built from the same bytes.
            if (
                acceptance_policy.sha256_file(draft) != draft_sha
                or draft_sha != record["artifact"]["sha256"]
            ):
                raise AcceptanceError(
                    "the staged draft changed after the verification record was made; re-run "
                    "verify-stage before approving"
                )
            if (
                policy.path is not None
                and acceptance_policy.sha256_file(policy.path) != policy.sha256
            ):
                raise AcceptanceError(
                    "the acceptance policy changed after the verification record was made; "
                    "re-run verify-stage under the current signed policy"
                )
            target_bytes = (json.dumps(candidate, indent=2) + "\n").encode("utf-8")
            expected_sha = acceptance_policy.sha256_bytes(target_bytes)

            grant = write_authorization.authorize_write(
                workspace,
                issue=args.issue,
                path=target_rel,
                op=write_authorization.OP_WRITE,
                issuer=args.approver,
                issuer_kind=write_authorization.ISSUER_KIND_VERIFIER_AGENT,
                ttl_seconds=900,
                one_shot=True,
                note=(
                    f"acceptance verification={record['verification_id']} "
                    f"draft={draft_sha} policy={policy.sha256} event={policy.event_hash}"
                ),
                descriptor=descriptor,
                verification_record=record,
            )

            # Build and validate the audit row before promotion, so a row that
            # cannot be recorded cannot promote the artifact. It is appended
            # last, after the canonical write succeeds.
            # Chainlink #289: the chosen record may live in a uid-suffixed
            # file (a same-id collision under #288), so cite the file the
            # reader actually loaded, not a path rebuilt from the id.
            verification_file = acceptance_policy.stored_verification_path(
                workspace, record
            )
            approval_registrations = None
            if (
                getattr(policy, "separation", acceptance_policy.SEPARATION_OS_USER)
                == acceptance_policy.SEPARATION_REGISTERED_AGENT
            ):
                approval_registrations = acceptance_policy.registered_agent_registration_ids(
                    record,
                    workspace=workspace,
                    policy=policy,
                    descriptor=descriptor,
                    registrations=registrations,
                )
            approval_row = acceptance_policy.build_approval_record(
                stage=args.stage,
                artifact_path=target_rel,
                artifact_sha256=expected_sha,
                artifact_kind=kind,
                risk_tier=risk_tier,
                author_identity=record["author"]["identity"],
                author_run_id=record["author"]["run_id"],
                author_uid=record["author"]["uid"],
                author_username=record["author"]["username"],
                verifier_identity=args.approver,
                verifier_run_id=args.approver_run,
                verifier_uid=approver_os["uid"],
                verifier_username=approver_os["username"],
                verification_id=record["verification_id"],
                verification_path_rel=acceptance_policy.workspace_rel(verification_file, workspace),
                verification_sha256=acceptance_policy.sha256_file(verification_file),
                policy=policy,
                authority=authority,
                grant_id=grant.grant_id,
                reviewer=reviewer,
                reviewed_at=reviewed_at,
                agent_registrations=approval_registrations,
            )
            acceptance_policy.validate_approval_record(approval_row)
        except (
            WriteAuthorizationError,
            ApprovalRefused,
            DraftNotStaged,
            PipelineError,
            AcceptanceError,
            OSError,
            json.JSONDecodeError,
            UnicodeDecodeError,
        ) as exc:
            # Nothing was promoted: the grant was issued but the approval
            # refused. No supported way exists to remove an append-only line,
            # so record the withdrawal the reader honors; a withdrawal that
            # itself fails is reported with the still-active grant id.
            stale_grant = None
            if grant is not None:
                stale_grant = _revoke_failed_approval_grant(
                    workspace,
                    grant,
                    reason=f"approval refused after grant issuance: {exc}",
                )
            pending += 1
            reason = f"approval under policy was refused: {exc}"
            if stale_grant:
                reason += f"; {stale_grant}"
            command = (
                f"ligature approve {shlex.quote(target_rel)} --reviewer \"$REVIEWER\""
            )
            record_path, script_path = acceptance_policy.write_pending_step(
                workspace,
                stage=args.stage,
                artifact_path=target_rel,
                artifact_sha256=draft_sha,
                reason=reason,
                command=command,
                policy=policy,
                verification_id=record["verification_id"],
            )
            refused = {
                **common,
                "kind": kind,
                "risk_tier": risk_tier,
                "status": "pending-human",
                "reason": reason,
                "pending_record": str(record_path),
                "script": str(script_path),
            }
            if stale_grant:
                refused["active_grant_id"] = grant.grant_id
            results.append(refused)
            continue

        # Chainlink #286: snapshot the target before promotion. `approve()`
        # re-reads the draft itself, so a concurrent edit is validated against
        # the OLD in-memory candidate and promoted; the snapshot lets this
        # command restore the pre-promotion target instead of leaving bytes
        # no validator saw.
        try:
            previous_target = target.read_bytes() if target.exists() else None
        except OSError as exc:
            stale_grant = _revoke_failed_approval_grant(
                workspace,
                grant,
                reason=f"approval refused before the target could be snapshotted: {exc}",
            )
            pending += 1
            reason = (
                "approval under policy was refused: cannot snapshot the target before "
                f"promotion ({exc})"
            )
            if stale_grant:
                reason += f"; {stale_grant}"
            command = (
                f"ligature approve {shlex.quote(target_rel)} --reviewer \"$REVIEWER\""
            )
            record_path, script_path = acceptance_policy.write_pending_step(
                workspace,
                stage=args.stage,
                artifact_path=target_rel,
                artifact_sha256=draft_sha,
                reason=reason,
                command=command,
                policy=policy,
                verification_id=record["verification_id"],
            )
            refused = {
                **common,
                "kind": kind,
                "risk_tier": risk_tier,
                "status": "pending-human",
                "reason": reason,
                "pending_record": str(record_path),
                "script": str(script_path),
            }
            if stale_grant:
                refused["active_grant_id"] = grant.grant_id
            results.append(refused)
            continue

        # Chainlink #286: a separate try. `approve()` may fail after writing
        # the target and deleting the draft (the review-log append is last),
        # which is a promoted-but-unaudited partial state, not a refusal.
        try:
            # Last-moment re-read: the grant and approval row took time to
            # build, and `approve()` re-reads the draft itself. Refuse a draft
            # that changed in that window instead of promoting it; the target
            # snapshot below is the backstop for anything narrower.
            if acceptance_policy.sha256_file(draft) != draft_sha:
                raise AcceptanceError(
                    "the staged draft changed after the grant was issued; re-run verify-stage "
                    "before approving"
                )
            checkpoint_approve(
                draft,
                target,
                reviewer=reviewer,
                reviewed_at=reviewed_at,
                review_log=_workspace_review_log(workspace),
                validate_fn=validator,
            )
        except (
            WriteAuthorizationError,
            ApprovalRefused,
            DraftNotStaged,
            PipelineError,
            AcceptanceError,
            OSError,
            json.JSONDecodeError,
            UnicodeDecodeError,
        ) as exc:
            promotion_error: Exception | None = exc
        else:
            promotion_error = None

        target_matches = _sha256_matches(target, expected_sha)
        draft_consumed = not draft.exists()
        target_changed = _target_bytes_changed(target, previous_target)

        if promotion_error is not None:
            if target_matches and (target_changed or draft_consumed):
                # The validated bytes are at the target but the approval could
                # not be recorded. Leave the validated artifact in place (it is
                # not unvalidated content) and report the partial state.
                stale_grant = _revoke_failed_approval_grant(
                    workspace,
                    grant,
                    reason=(
                        "the artifact was promoted but the approval could not be recorded: "
                        f"{promotion_error}"
                    ),
                )
                failures += 1
                reason = (
                    "the artifact was promoted but the approval could not be recorded "
                    f"(partial state): {promotion_error}"
                )
                if stale_grant:
                    reason += f"; {stale_grant}"
                failed = {
                    **common,
                    "kind": kind,
                    "risk_tier": risk_tier,
                    "status": "failed",
                    "reason": reason,
                }
                if stale_grant:
                    failed["active_grant_id"] = grant.grant_id
                results.append(failed)
                continue
            if target_changed:
                # The target changed but does not hold the validated bytes: a
                # concurrent draft edit was promoted, or the write itself was
                # partial. Restore, never leave it in place.
                restore_problem = _restore_promoted_target(target, previous_target)
                stale_grant = _revoke_failed_approval_grant(
                    workspace,
                    grant,
                    reason="the promotion wrote bytes other than the validated draft",
                )
                failures += 1
                reason = (
                    "the promotion wrote bytes other than the validated draft and then failed "
                    f"({promotion_error}); the target was restored and no approval row was "
                    "appended (partial state)"
                )
                if restore_problem:
                    reason += f"; {restore_problem}"
                if stale_grant:
                    reason += f"; {stale_grant}"
                failed = {
                    **common,
                    "kind": kind,
                    "risk_tier": risk_tier,
                    "status": "failed",
                    "reason": reason,
                }
                if stale_grant:
                    failed["active_grant_id"] = grant.grant_id
                results.append(failed)
                continue
            # Nothing was written: an ordinary refusal.
            stale_grant = _revoke_failed_approval_grant(
                workspace,
                grant,
                reason=f"approval refused after grant issuance: {promotion_error}",
            )
            pending += 1
            reason = f"approval under policy was refused: {promotion_error}"
            if stale_grant:
                reason += f"; {stale_grant}"
            command = (
                f"ligature approve {shlex.quote(target_rel)} --reviewer \"$REVIEWER\""
            )
            record_path, script_path = acceptance_policy.write_pending_step(
                workspace,
                stage=args.stage,
                artifact_path=target_rel,
                artifact_sha256=draft_sha,
                reason=reason,
                command=command,
                policy=policy,
                verification_id=record["verification_id"],
            )
            refused = {
                **common,
                "kind": kind,
                "risk_tier": risk_tier,
                "status": "pending-human",
                "reason": reason,
                "pending_record": str(record_path),
                "script": str(script_path),
            }
            if stale_grant:
                refused["active_grant_id"] = grant.grant_id
            results.append(refused)
            continue

        if not target_matches:
            # The promotion succeeded but wrote bytes other than the ones
            # validated and recorded (a concurrent draft edit). Restore the
            # pre-promotion target and report the partial state rather than
            # claiming an approval whose audit row would be untrue.
            restore_problem = _restore_promoted_target(target, previous_target)
            stale_grant = _revoke_failed_approval_grant(
                workspace,
                grant,
                reason="promoted artifact hash differs from the validated draft",
            )
            failures += 1
            reason = (
                "the promoted artifact hash differs from the validated draft; the target was "
                "restored to its pre-promotion bytes and no approval row was appended "
                "(partial state)"
            )
            if restore_problem:
                reason += f"; {restore_problem}"
            if stale_grant:
                reason += f"; {stale_grant}"
            failed = {
                **common,
                "kind": kind,
                "risk_tier": risk_tier,
                "status": "failed",
                "reason": reason,
            }
            if stale_grant:
                failed["active_grant_id"] = grant.grant_id
            results.append(failed)
            continue

        try:
            acceptance_policy.append_approval(workspace, approval_row)
        except (AcceptanceError, OSError) as exc:
            # Chainlink #286: the grant must not stay live for an approval that
            # was never recorded; a failed withdrawal is reported, not raised.
            stale_grant = _revoke_failed_approval_grant(
                workspace,
                grant,
                reason=f"the approval row was not appended: {exc}",
            )
            failures += 1
            reason = (
                f"artifact was promoted but the approval row was not appended "
                f"(partial state): {exc}"
            )
            if stale_grant:
                reason += f"; {stale_grant}"
            failed = {
                **common,
                "kind": kind,
                "risk_tier": risk_tier,
                "status": "failed",
                "reason": reason,
            }
            if stale_grant:
                failed["active_grant_id"] = grant.grant_id
            results.append(failed)
            continue

        results.append(
            {
                **common,
                "kind": kind,
                "risk_tier": risk_tier,
                "status": "approved",
                "verification_id": record["verification_id"],
                "grant_id": grant.grant_id,
                "approval_id": approval_row["approval_id"],
                "artifact_sha256": approval_row["artifact"]["sha256"],
                "policy_sha256": policy.sha256,
            }
        )

    if args.json:
        print(json.dumps({"stage": args.stage, "results": results, "pending": pending, "failed": failures}, indent=2, sort_keys=True))
    else:
        for result in results:
            status = result["status"]
            print(f"{status}: {result['artifact']}")
            if status == "approved":
                print(
                    f"  verification {result['verification_id']}, grant {result['grant_id']}, "
                    f"approval {result['approval_id']}"
                )
            else:
                print(f"  reason: {result.get('reason')}")
                if result.get("script"):
                    print(f"  script: {result['script']} (DRY=1 by default)")
    if failures:
        return 1
    return 3 if pending else 0


def _stage_check_empty_report(
    stage: str,
    *,
    policy=None,
    errors: list[dict] | None = None,
) -> dict:
    summary = {"ready": 0, "blocked": 0, "pending-human": 0, "complete": 0}
    return {
        "schema_version": "1.0",
        "kind": acceptance_policy.STAGE_CHECK_KIND,
        "stage": stage,
        "read_only": True,
        "manifest": (
            {
                "path": policy.stage_manifest_path,
                "sha256": policy.stage_manifest_sha256,
            }
            if policy is not None and policy.stage_manifest is not None
            else None
        ),
        "policy": (
            {
                "path": policy.rel_path,
                "sha256": policy.sha256,
                "event_sha256": policy.event_hash,
                "policy_id": policy.policy_id,
                "version": policy.version,
            }
            if policy is not None and policy.signed
            else None
        ),
        "artifacts": [],
        "summary": summary,
        "errors": list(errors or []),
    }


def cmd_check_stage(args: argparse.Namespace) -> int:
    """`ligature check-stage --stage <id> [--json]` (chainlink #294).

    Read-only orchestration view over a signed stage manifest and the
existing verification/approval evidence. For each discovered stage artifact
    it replays the same validation and separation rules `verify-stage` and
    `approve-stage` use and reports ``ready``, ``blocked``, ``pending-human``
    or ``complete`` with machine-readable reason codes and a next action.
    Nothing is written: no verification record, grant, approval row or
    pending-human step.
    """
    workspace = Path(args.workspace).resolve()
    descriptor = load_project_descriptor(args.descriptor, workspace)
    try:
        policy = _acceptance_policy_for(args, workspace, descriptor)
    except AcceptanceError as exc:
        if args.json:
            report = _stage_check_empty_report(
                args.stage,
                errors=[{"code": "manifest-invalid", "message": str(exc)}],
            )
            print(json.dumps(report, indent=2, sort_keys=True))
            return 1
        raise PipelineError(str(exc)) from exc

    records, record_problems = acceptance_policy.read_verification_records(workspace)
    approvals, approval_problems = acceptance_policy.read_approvals(workspace)
    global_errors: list[dict] = []
    for problem in record_problems:
        global_errors.append({"code": "corrupt-verification-record", "message": problem})
    for problem in approval_problems:
        global_errors.append({"code": "corrupt-approval-ledger", "message": problem})
    stage_registrations = None
    stage_registration_problems = None
    if (
        getattr(policy, "separation", acceptance_policy.SEPARATION_OS_USER)
        == acceptance_policy.SEPARATION_REGISTERED_AGENT
    ):
        stage_registrations, stage_registration_problems = (
            acceptance_policy.read_agent_registrations(workspace)
        )
        for problem in stage_registration_problems:
            global_errors.append(
                {"code": "corrupt-agent-registration-ledger", "message": problem}
            )

    manifest = policy.stage_manifest
    stage_declarations: list[dict] = []
    if manifest is not None:
        want_stage = args.stage.strip().lower().replace("_", "-")
        for stage_entry in manifest.get("stages") or []:
            if str(stage_entry.get("stage", "")).strip().lower().replace("_", "-") == want_stage:
                stage_declarations = list(stage_entry.get("artifacts") or [])
                break

    def declaration_for(rel: str) -> dict | None:
        for declaration in stage_declarations:
            if write_authorization.protecting_pattern(
                list(declaration.get("permitted_paths") or []), rel
            ) is not None:
                return declaration
        return None

    permitted_patterns = [
        pattern
        for declaration in stage_declarations
        for pattern in (declaration.get("permitted_paths") or [])
        if isinstance(pattern, str)
    ]
    skipped_dirs = {"vendor", "vendored", "target", "node_modules", "__pycache__"}
    # Chainlink #299: prune a vendored/target directory only when no manifest
    # pattern targets it, and name (as blocked) any symlink a pattern or draft
    # would otherwise have matched instead of dropping it silently.
    pattern_segments = {
        segment
        for pattern in permitted_patterns
        for segment in str(pattern).replace("\\", "/").split("/")
    }
    skipped_symlinks: list[str] = []

    def workspace_files() -> list[str]:
        """Files relevant to the manifest, never a symlink or vendored tree.

        Chainlink #298: walking the whole workspace on every check-stage made
        a large checkout expensive and let a symlinked file or vendored copy
        masquerade as a stage artifact. Descend only regular, non-hidden
        directories, prune vendored/target trees, and keep only files that
        match a manifest permitted_paths pattern or are staged drafts.
        """
        found: list[str] = []
        for dirpath, dirnames, filenames in os.walk(workspace, followlinks=False):
            current = Path(dirpath)
            kept_dirs: list[str] = []
            for name in sorted(dirnames):
                candidate = current / name
                try:
                    if candidate.is_symlink():
                        try:
                            link_rel = candidate.relative_to(workspace).as_posix()
                        except ValueError:
                            continue
                        if any(
                            str(pattern).replace("\\", "/").startswith(link_rel + "/")
                            or write_authorization.protecting_pattern(
                                [pattern], link_rel + "/x.json"
                            )
                            is not None
                            for pattern in permitted_patterns
                        ):
                            skipped_symlinks.append(link_rel)
                        continue
                    if not candidate.is_dir():
                        continue
                except OSError:
                    continue
                if name.startswith(".") or (
                    name in skipped_dirs and name not in pattern_segments
                ):
                    continue
                try:
                    rel_dir = candidate.relative_to(workspace).as_posix()
                except ValueError:
                    continue
                if rel_dir == "ci/results" or rel_dir.startswith("ci/results/"):
                    continue
                kept_dirs.append(name)
            dirnames[:] = kept_dirs
            for name in sorted(filenames):
                candidate = current / name
                try:
                    link = candidate.is_symlink()
                    if not link and not candidate.is_file():
                        continue
                except OSError:
                    continue
                try:
                    rel = candidate.relative_to(workspace).as_posix()
                except ValueError:
                    continue
                parts = rel.split("/")
                if any(part.startswith(".") for part in parts[:-1]):
                    continue
                if rel.startswith("ci/results/") or "/__pycache__/" in f"/{rel}":
                    continue
                allowed = rel.endswith(".draft")
                if not allowed:
                    if permitted_patterns:
                        allowed = any(
                            write_authorization.protecting_pattern([pattern], rel)
                            is not None
                            for pattern in permitted_patterns
                        )
                    else:
                        allowed = not stage_declarations
                if allowed:
                    # Only a stage-artifact-shaped symlink is worth naming: a
                    # symlinked source file under a write-allowance glob is
                    # not a stage artifact and must not block the stage.
                    if link and not (rel.endswith(".draft") or rel.endswith(".json")):
                        continue
                    if link:
                        skipped_symlinks.append(rel)
                    else:
                        found.append(rel)
        return found

    target_rels: set[str] = set()
    for raw in getattr(args, "artifact", []) or []:
        rel = str(raw).replace("\\", "/")
        rel = rel.removesuffix(".draft")
        target_rels.add(rel.strip("/"))
    files = workspace_files()
    for rel in files:
        if rel.endswith(".draft"):
            target_rels.add(rel[: -len(".draft")])
        if stage_declarations and any(
            write_authorization.protecting_pattern(
                list(declaration.get("permitted_paths") or []), rel
            )
            is not None
            for declaration in stage_declarations
        ):
            target_rels.add(rel)

    def infer_kind(target: Path, data: object, declaration: dict | None) -> str | None:
        if declaration is not None:
            return declaration.get("artifact_kind")
        try:
            return acceptance_policy.artifact_kind_for(target, data, workspace, descriptor)
        except AcceptanceError:
            return None

    artifact_reports: list[dict] = []
    stage_sampling_ledger = None
    stage_spot_check_ledger = None
    for rel in sorted(target_rels):
        target = workspace / rel
        draft = draft_path_for(target)
        if not target.exists() and not draft.exists():
            artifact_reports.append(
                {
                    "artifact": rel,
                    "kind": None,
                    "status": "blocked",
                    "reasons": [
                        {
                            "code": "missing-artifact",
                            "message": f"neither {rel} nor its staged draft exists",
                        }
                    ],
                    "next_action": None,
                }
            )
            continue
        declaration = declaration_for(rel)
        draft_data = None
        if draft.exists():
            try:
                draft_data = json.loads(draft.read_text())
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                artifact_reports.append(
                    {
                        "artifact": rel,
                        "kind": declaration.get("artifact_kind") if declaration else None,
                        "status": "blocked",
                        "reasons": [
                            {
                                "code": "invalid-artifact",
                                "message": f"staged draft {draft} cannot be read as JSON: {exc}",
                            }
                        ],
                        "next_action": None,
                    }
                )
                continue
        target_data = None
        if target.exists():
            try:
                target_data = json.loads(target.read_text())
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                target_data = None
        kind = infer_kind(target, draft_data if draft_data is not None else target_data, declaration)
        if kind is None:
            artifact_reports.append(
                {
                    "artifact": rel,
                    "kind": None,
                    "status": "blocked",
                    "reasons": [
                        {
                            "code": "unknown-artifact-kind",
                            "message": f"cannot classify {rel!r} as a stage artifact kind",
                        }
                    ],
                    "next_action": None,
                }
            )
            continue
        risk_tier = acceptance_policy.derived_risk_tier(policy, rel)

        # Replay manifest prerequisites (predecessor hashes and hand-off
        # evidence) before looking at draft/approval state.
        prerequisite_reasons: list[dict] = []
        if declaration is not None:
            prerequisite_reasons.extend(
                acceptance_policy.manifest_prerequisite_problems(workspace, declaration)
            )

        if not draft.exists() and target.exists():
            if prerequisite_reasons:
                artifact_reports.append(
                    {
                        "artifact": rel,
                        "kind": kind,
                        "status": "blocked",
                        "reasons": prerequisite_reasons,
                        "next_action": None,
                    }
                )
                continue
            if kind == "evidence":
                artifact_reports.append(
                    {
                        "artifact": rel,
                        "kind": kind,
                        "status": "complete",
                        "reasons": [
                            {
                                "code": "artifact-present",
                                "message": "evidence artifact is present at its canonical path",
                            }
                        ],
                        "next_action": None,
                    }
                )
                continue
            review = target_data.get("review") if isinstance(target_data, dict) else None
            if not isinstance(review, dict) or not review.get("reviewer") or not review.get("reviewed_at"):
                artifact_reports.append(
                    {
                        "artifact": rel,
                        "kind": kind,
                        "status": "blocked",
                        "reasons": [
                            {
                                "code": "unprovenanced-review",
                                "message": (
                                    f"canonical artifact {rel} has no review block; it cannot be "
                                    "complete without the sanctioned approval path"
                                ),
                            }
                        ],
                        "next_action": None,
                    }
                )
                continue
            gaps = review_checkpoint.review_provenance_gaps(
                workspace,
                {rel: review},
                review_checkpoint.review_log_path(workspace),
            )
            if gaps:
                artifact_reports.append(
                    {
                        "artifact": rel,
                        "kind": kind,
                        "status": "blocked",
                        "reasons": [
                            {
                                "code": "unprovenanced-review",
                                "message": gap,
                            }
                            for gap in gaps
                        ],
                        "next_action": None,
                    }
                )
                continue
            reviewer = str(review.get("reviewer") or "")
            reason_code = "human-approved"
            reason_message = (
                f"approved by {reviewer} at {review.get('reviewed_at')} and recorded in "
                "the review log"
            )
            if reviewer.startswith("verifier-agent:"):
                target_sha = acceptance_policy.sha256_file(target)
                matching_rows = [
                    row
                    for row in approvals
                    if (row.get("artifact") or {}).get("path") == rel
                    and (row.get("artifact") or {}).get("sha256") == target_sha
                ]
                if not matching_rows:
                    artifact_reports.append(
                        {
                            "artifact": rel,
                            "kind": kind,
                            "status": "blocked",
                            "reasons": [
                                {
                                    "code": "missing-approval-evidence",
                                    "message": (
                                        f"{rel} was approved by {reviewer} but no acceptance "
                                        "approval row matches its current bytes"
                                    ),
                                }
                            ],
                            "next_action": None,
                        }
                    )
                    continue
                row = matching_rows[-1]
                recorded_policy = row.get("policy") or {}
                policy_stale = (
                    policy.signed
                    and (
                        recorded_policy.get("sha256") != policy.sha256
                        or (
                            policy.event_hash is not None
                            and recorded_policy.get("event_sha256") != policy.event_hash
                        )
                    )
                )
                if policy_stale:
                    artifact_reports.append(
                        {
                            "artifact": rel,
                            "kind": kind,
                            "status": "blocked",
                            "reasons": [
                                {
                                    "code": "stale-approval-evidence",
                                    "message": (
                                        f"approval {row.get('approval_id')} for {rel} was made "
                                        "under a different policy acceptance event"
                                    ),
                                }
                            ],
                            "next_action": None,
                        }
                    )
                    continue
                reason_code = "verifier-approved"
                reason_message = (
                    f"approved by {reviewer} at {review.get('reviewed_at')} with acceptance "
                    f"approval {row.get('approval_id')}"
                )
            artifact_reports.append(
                {
                    "artifact": rel,
                    "kind": kind,
                    "status": "complete",
                    "reasons": [{"code": reason_code, "message": reason_message}],
                    "next_action": None,
                }
            )
            continue

        # A staged draft exists: it is ready, blocked, or waiting on a human.
        if prerequisite_reasons:
            artifact_reports.append(
                {
                    "artifact": rel,
                    "kind": kind,
                    "status": "blocked",
                    "reasons": prerequisite_reasons,
                    "next_action": None,
                }
            )
            continue

        authority, authority_reasons = acceptance_policy.effective_policy_authority(
            policy,
            args.stage,
            kind,
            risk_tier,
            rel,
            lane=acceptance_policy.Lane.ARTIFACT_APPROVAL,
            descriptor=descriptor,
        )
        if authority == acceptance_policy.AUTHORITY_HUMAN:
            reasons = authority_reasons or [
                {
                    "code": "policy-human-required",
                    "message": f"{kind} at {risk_tier} risk is human-required",
                }
            ]
            artifact_reports.append(
                {
                    "artifact": rel,
                    "kind": kind,
                    "risk_tier": risk_tier,
                    "status": "pending-human",
                    "reasons": reasons,
                    "next_action": {
                        "kind": "human-required",
                        "command": (
                            f"ligature approve {shlex.quote(rel)} --reviewer \"$REVIEWER\""
                        ),
                    },
                }
            )
            continue
        if declaration is None:
            # No manifest declaration: opt-in stage orchestration treats the
            # artifact as human-required rather than guessing an agent role.
            artifact_reports.append(
                {
                    "artifact": rel,
                    "kind": kind,
                    "risk_tier": risk_tier,
                    "status": "pending-human",
                    "reasons": [
                        {
                            "code": "manifest-undeclared",
                            "message": (
                                f"{kind} at {rel!r} has no stage manifest declaration; "
                                "missing declaration means human-required"
                            ),
                        }
                    ],
                    "next_action": {
                        "kind": "human-required",
                        "command": (
                            f"ligature approve {shlex.quote(rel)} --reviewer \"$REVIEWER\""
                        ),
                    },
                }
            )
            continue

        roles = acceptance_policy.declaration_roles(declaration, descriptor)
        verifier_identity = roles["verifier"]["identity"]
        verifier_run_hint = roles["verifier"]["run_id"]
        draft_sha = acceptance_policy.sha256_file(draft)
        try:
            candidates = _matching_verifications(
                records,
                target_rel=rel,
                artifact_sha256=draft_sha,
                artifact_kind=kind,
                risk_tier=risk_tier,
                approver=verifier_identity,
                approver_run=verifier_run_hint,
                policy=policy,
            )
        except (AcceptanceError, TypeError):
            candidates = []
        ordered = sorted(
            candidates,
            key=lambda item: (item.get("logged_at") or "", item.get("verification_id") or ""),
            reverse=True,
        )
        chosen = None
        rejected_reasons: list[dict] = []
        for record in ordered:
            record_issues: list[dict] = []
            if (
                getattr(policy, "separation", acceptance_policy.SEPARATION_OS_USER)
                == acceptance_policy.SEPARATION_REGISTERED_AGENT
            ):
                separation = acceptance_policy.registered_agent_separation_error(
                    record.get("author") or {},
                    record.get("verifier") or {},
                    policy=policy,
                    descriptor=descriptor,
                    record_logged_at=record.get("logged_at"),
                    workspace=workspace,
                    registrations=stage_registrations,
                    registration_problems=stage_registration_problems,
                )
            else:
                separation = acceptance_policy.os_separation_error(
                    record.get("author") or {},
                    record.get("verifier") or {},
                    record.get("verifier") or {},
                )
            if separation is not None:
                record_issues.append(
                    {
                        "code": separation.code,
                        "verification_id": record.get("verification_id"),
                        "message": str(separation),
                    }
                )
            for problem in acceptance_policy.manifest_record_problems(
                declaration, descriptor, record
            ):
                item = dict(problem)
                item.setdefault("verification_id", record.get("verification_id"))
                record_issues.append(item)
            if authority == acceptance_policy.AUTHORITY_AUTO:
                mechanical = acceptance_policy.mechanical_pass_problem(record)
                if mechanical is not None:
                    record_issues.append(
                        {
                            "code": "not-mechanical-pass",
                            "verification_id": record.get("verification_id"),
                            "message": mechanical,
                        }
                    )
            if record_issues:
                rejected_reasons.extend(record_issues)
                continue
            chosen = record
            break
        if chosen is not None:
            # Chainlink #298: replay the same commit-reveal sampling and
            # spot-check gate approve-stage applies. Reporting ready while a
            # sampled approval still awaits a batch or a human confirm would
            # advertise a next action that can never approve the artifact.
            sampling_active = bool(
                policy.signed and not policy.revoked and policy.spot_check_rate > 0
            )
            sampling_status = "not-covered"
            sampling_batch = None
            if sampling_active:
                try:
                    if stage_sampling_ledger is None:
                        stage_sampling_ledger = acceptance_policy.read_sampling_events(
                            workspace, descriptor
                        )
                    sampling_status, sampling_batch = acceptance_policy.sampling_decision_for(
                        workspace,
                        descriptor,
                        verification_id=chosen["verification_id"],
                        verification_sha256=chosen["record_sha256"],
                        artifact_path=chosen["artifact"]["path"],
                        artifact_sha256=draft_sha,
                        policy_path=policy.rel_path or "",
                        policy_sha256=policy.sha256 or "",
                        policy_event_sha256=policy.event_hash or "",
                        _loaded=stage_sampling_ledger,
                    )
                except AcceptanceError as exc:
                    artifact_reports.append(
                        {
                            "artifact": rel,
                            "kind": kind,
                            "risk_tier": risk_tier,
                            "verification_id": chosen.get("verification_id"),
                            "status": "blocked",
                            "reasons": [
                                {
                                    "code": "sampling-ledger-invalid",
                                    "message": str(exc),
                                }
                            ],
                            "next_action": None,
                        }
                    )
                    continue
            if sampling_active and sampling_status in ("not-covered", "pending"):
                if sampling_status == "pending":
                    sampling_reason = (
                        f"approval {chosen['verification_id']} is a candidate in sampling batch "
                        f"{sampling_batch['batch_id']} but the batch is not closed yet; "
                        "no candidate has sampling authority before the signed secret reveal"
                    )
                else:
                    sampling_reason = (
                        f"approval {chosen['verification_id']} is not covered by any closed "
                        "commit-reveal sampling batch under "
                        f"{policy.rel_path} (spot_check_rate {policy.spot_check_rate:g}); a human "
                        "must open, seal and close a batch with `ligature spot-check-batch` before "
                        "this approval can proceed"
                    )
                artifact_reports.append(
                    {
                        "artifact": rel,
                        "kind": kind,
                        "risk_tier": risk_tier,
                        "verification_id": chosen.get("verification_id"),
                        "status": "pending-human",
                        "reasons": [
                            {
                                "code": f"sampling-{sampling_status}",
                                "message": sampling_reason,
                            }
                        ],
                        "next_action": {
                            "kind": "spot-check-batch",
                            "command": "ligature spot-check-batch --help",
                        },
                    }
                )
                continue
            if sampling_active and sampling_status == "selected":
                try:
                    if stage_spot_check_ledger is None:
                        stage_spot_check_ledger = acceptance_policy.read_spot_checks(
                            workspace, descriptor
                        )
                    spot = acceptance_policy.spot_check_decision_for(
                        workspace,
                        descriptor,
                        verification_id=chosen["verification_id"],
                        verification_sha256=chosen["record_sha256"],
                        policy_sha256=policy.sha256 or "",
                        policy_event_sha256=policy.event_hash or "",
                        artifact_sha256=draft_sha,
                        sampling_batch_id=sampling_batch["batch_id"],
                        sampling_commitment=sampling_batch["commitment"],
                        _loaded=stage_spot_check_ledger,
                    )
                except AcceptanceError as exc:
                    artifact_reports.append(
                        {
                            "artifact": rel,
                            "kind": kind,
                            "risk_tier": risk_tier,
                            "verification_id": chosen.get("verification_id"),
                            "status": "blocked",
                            "reasons": [
                                {
                                    "code": "spot-check-ledger-invalid",
                                    "message": str(exc),
                                }
                            ],
                            "next_action": None,
                        }
                    )
                    continue
                spot_decision = spot.get("decision") if spot else None
                if spot_decision != "confirm":
                    if spot_decision == "reject":
                        spot_reason = (
                            f"a signed human spot-check rejected approval "
                            f"{chosen['verification_id']} under {policy.rel_path}; the rejection "
                            "is terminal, and this artifact is not approved -- a fresh "
                            "verification and sampling batch (or human adjudication) is required"
                        )
                        spot_action = {
                            "kind": "verify-stage",
                            "command": (
                                f"ligature verify-stage {shlex.quote(args.stage)} --artifact "
                                f"{shlex.quote(rel)} --verifier "
                                f"{shlex.quote(verifier_identity)} --verifier-run "
                                f"{shlex.quote(verifier_run_hint or '<verifier-run>')} "
                                f"--author {shlex.quote(roles['producer']['identity'])} --author-run "
                                f"{shlex.quote(roles['producer']['run_id'] or '<author-run>')} --policy "
                                + shlex.quote(
                                    policy.rel_path or acceptance_policy.DEFAULT_POLICY_REL
                                )
                            ),
                        }
                        spot_code = "spot-check-rejected"
                    else:
                        spot_reason = (
                            f"approval {chosen['verification_id']} was selected by sampling batch "
                            f"{sampling_batch['batch_id']} under {policy.rel_path} "
                            f"(spot_check_rate {policy.spot_check_rate:g}); a signed human "
                            "confirm or reject is required before approval"
                        )
                        spot_action = {
                            "kind": "spot-check-approval",
                            "command": (
                                "ligature spot-check-approval "
                                f"--verification-id {shlex.quote(chosen['verification_id'])} "
                                f"--batch-id {shlex.quote(sampling_batch['batch_id'])} "
                                '--decision confirm --reviewer "$REVIEWER" '
                                '--signing-key "$POLICY_SIGNING_KEY" '
                                '--allowed-signers "$POLICY_ALLOWED_SIGNERS"'
                            ),
                        }
                        spot_code = "spot-check-pending"
                    artifact_reports.append(
                        {
                            "artifact": rel,
                            "kind": kind,
                            "risk_tier": risk_tier,
                            "verification_id": chosen.get("verification_id"),
                            "status": "pending-human",
                            "reasons": [{"code": spot_code, "message": spot_reason}],
                            "next_action": spot_action,
                        }
                    )
                    continue
            approver_identity = verifier_identity
            approver_run = roles["approver"]["run_id"] or roles["verifier"]["run_id"] or "<run-id>"
            artifact_reports.append(
                {
                    "artifact": rel,
                    "kind": kind,
                    "risk_tier": risk_tier,
                    "status": "ready",
                    "verification_id": chosen.get("verification_id"),
                    "reasons": [
                        {
                            "code": "verification-passed",
                            "message": (
                                f"verification {chosen.get('verification_id')} passed for the "
                                "current draft under the current policy and manifest"
                            ),
                        }
                    ],
                    "next_action": {
                        "kind": "approve-stage",
                        "command": (
                            f"ligature approve-stage {shlex.quote(args.stage)} --artifact "
                            f"{shlex.quote(rel)} --issue <N> --approver "
                            f"{shlex.quote(approver_identity)} --approver-run "
                            f"{shlex.quote(approver_run)}"
                        ),
                    },
                }
            )
            continue
        if rejected_reasons:
            artifact_reports.append(
                {
                    "artifact": rel,
                    "kind": kind,
                    "risk_tier": risk_tier,
                    "status": "blocked",
                    "reasons": rejected_reasons,
                    "next_action": None,
                }
            )
            continue
        same_artifact_records = [
            record
            for record in records
            if (record.get("artifact") or {}).get("path") == rel
            and (record.get("verifier") or {}).get("identity") == verifier_identity
        ]
        # Chainlink #299: a record stored as `fail` because a manifest-required
        # check was missing never reaches the matching step above. Name the
        # missing check; re-running verify-stage cannot fix it by itself.
        failed_manifest = []
        for record in same_artifact_records:
            if (
                record.get("result") == "fail"
                and (record.get("artifact") or {}).get("sha256") == draft_sha
            ):
                for problem in acceptance_policy.manifest_required_check_problems(
                    declaration, record
                ):
                    item = dict(problem)
                    item.setdefault("verification_id", record.get("verification_id"))
                    failed_manifest.append(item)
        if failed_manifest:
            artifact_reports.append(
                {
                    "artifact": rel,
                    "kind": kind,
                    "risk_tier": risk_tier,
                    "status": "blocked",
                    "reasons": failed_manifest,
                    "next_action": None,
                }
            )
            continue
        if same_artifact_records:
            artifact_reports.append(
                {
                    "artifact": rel,
                    "kind": kind,
                    "risk_tier": risk_tier,
                    "status": "blocked",
                    "reasons": [
                        {
                            "code": "stale-verification-record",
                            "verification_id": same_artifact_records[-1].get("verification_id"),
                            "message": (
                                "existing verification record no longer matches the current "
                                "draft hash, policy acceptance event, kind/tier or run"
                            ),
                        }
                    ],
                    "next_action": {
                        "kind": "verify-stage",
                        "command": (
                            f"ligature verify-stage {shlex.quote(args.stage)} --artifact "
                            f"{shlex.quote(rel)} --author "
                            f"{shlex.quote(roles['producer']['identity'])} --author-run "
                            f"{shlex.quote(roles['producer']['run_id'] or '<author-run>')} --verifier "
                            f"{shlex.quote(verifier_identity)} --verifier-run "
                            f"{shlex.quote(verifier_run_hint or '<verifier-run>')}"
                        ),
                    },
                }
            )
            continue
        artifact_reports.append(
            {
                "artifact": rel,
                "kind": kind,
                "risk_tier": risk_tier,
                "status": "ready",
                "reasons": [
                    {
                        "code": "needs-verification",
                        "message": (
                            "no verification record exists for the current draft; the declared "
                            "verifier may run verify-stage next"
                        ),
                    }
                ],
                "next_action": {
                    "kind": "verify-stage",
                    "command": (
                        f"ligature verify-stage {shlex.quote(args.stage)} --artifact "
                        f"{shlex.quote(rel)} --author "
                        f"{shlex.quote(roles['producer']['identity'])} --author-run "
                        f"{shlex.quote(roles['producer']['run_id'] or '<author-run>')} --verifier "
                        f"{shlex.quote(verifier_identity)} --verifier-run "
                        f"{shlex.quote(verifier_run_hint or '<verifier-run>')}"
                    ),
                },
            }
        )

    for link_rel in sorted(set(skipped_symlinks)):
        artifact_reports.append(
            {
                "artifact": link_rel,
                "kind": None,
                "risk_tier": None,
                "verification_id": None,
                "status": "blocked",
                "reasons": [
                    {
                        "code": "symlink-not-followed",
                        "message": (
                            f"{link_rel} is a symlink; check-stage never follows symlinks, so it "
                            "cannot be treated as a stage artifact -- replace it with a regular file"
                        ),
                    }
                ],
                "next_action": None,
            }
        )

    summary = {"ready": 0, "blocked": 0, "pending-human": 0, "complete": 0}
    for item in artifact_reports:
        summary[item["status"]] = summary.get(item["status"], 0) + 1
    report = _stage_check_empty_report(args.stage, policy=policy, errors=global_errors)
    report["artifacts"] = artifact_reports
    report["summary"] = summary
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(f"stage {args.stage}: {summary['complete']} complete, {summary['ready']} ready, "
              f"{summary['blocked']} blocked, {summary['pending-human']} pending-human")
        for item in artifact_reports:
            print(f"{item['status']}: {item['artifact']} ({item.get('kind')})")
            for reason in item.get("reasons") or []:
                print(f"  - [{reason['code']}] {reason['message']}")
        for error in global_errors:
            print(f"ERROR [{error['code']}]: {error['message']}", file=sys.stderr)
    if global_errors or summary["blocked"]:
        return 1
    if summary["pending-human"]:
        return 3
    return 0


def cmd_register_agent(args: argparse.Namespace) -> int:
    """`ligature register-agent --role author|verifier --identity ID --run RUN`
    (chainlink #306).

    Append one self-hashed declaration of an agent's declared role before it
    makes ligature-related changes, in ci/results/agent_registrations.jsonl.
    This is evidence of a declared role, not tamper-resistant proof.
    Exit codes: 0 recorded; 2 refused (invalid role/identity/run or
    unreadable/unwritable registration ledger)."""
    workspace = Path(args.workspace).resolve()
    if not workspace.is_dir():
        print(f"error: workspace {workspace} does not exist", file=sys.stderr)
        return 2
    policy_path = Path(args.policy) if getattr(args, "policy", None) else None
    if policy_path is not None and not policy_path.is_absolute():
        policy_path = workspace / policy_path
    warnings: list[str] = []
    try:
        record = acceptance_policy.register_agent(
            workspace,
            role=args.role,
            identity=args.identity,
            run_id=args.run,
            model=args.model,
            descriptor_path=getattr(args, "descriptor", None),
            policy_path=policy_path,
            warnings=warnings,
        )
    except (acceptance_policy.AcceptanceError, OSError) as exc:
        for warning in warnings:
            print(f"warning: {warning}", file=sys.stderr)
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    print(
        f"registered agent: role={record['role']} identity={record['identity']} "
        f"run={record['run_id']} registration_id={record['registration_id']}"
    )
    print(f"ledger: {acceptance_policy.AGENT_REGISTRATIONS_REL}")
    return 0


def cmd_sign_acceptance_policy(args: argparse.Namespace) -> int:
    """`ligature sign-acceptance-policy --reviewer <human>` (chainlink #283).

    The one human act per project/stage: stamp the policy's review block and
    pin its exact bytes in ci/results/acceptance_policy.jsonl with a real
    `ssh-keygen -Y` signature (chainlink #285). Refuses a non-protected
    policy path, an undeclared/automation identity, an invalid rule set, a
    re-signature at identical bytes, an unverifiable signature, a signer
    list that is not the descriptor's anchor, and a missing ssh-keygen
    (except `--print-signing-payload`, which signs nothing locally).
    """
    workspace = Path(args.workspace).resolve()
    descriptor = load_project_descriptor(args.descriptor, workspace)
    policy_path = Path(args.policy) if args.policy else None
    if policy_path is not None and not policy_path.is_absolute():
        policy_path = workspace / policy_path
    try:
        policy, entry = acceptance_policy.sign_policy(
            workspace,
            descriptor,
            reviewer=args.reviewer,
            policy_path=policy_path,
            reviewed_at=args.reviewed_at,
            signing_key=Path(args.signing_key) if args.signing_key else None,
            signature_path=Path(args.signature) if args.signature else None,
            allowed_signers_path=Path(args.allowed_signers) if args.allowed_signers else None,
            signer=args.signer,
            print_payload=args.print_signing_payload,
        )
    except AcceptanceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.print_signing_payload:
        # Exactly the bytes `ssh-keygen -Y sign -n ligature-policy` must sign.
        # No trailing newline is added here: the payload already ends with one.
        # Chainlink #288: the row pins `reviewed_at`, so name the stamp the
        # payload contains. Signing with a different (or defaulted) date on
        # the submission run produces a row that cannot verify.
        print(
            f"reviewed-at: {entry['reviewed_at']}",
            file=sys.stderr,
        )
        print(
            "pass the same --reviewed-at "
            f"{entry['reviewed_at']} when you submit the signature with --signature",
            file=sys.stderr,
        )
        payload = acceptance_policy.policy_signature_payload(entry)
        stream = getattr(sys.stdout, "buffer", None)
        if stream is not None:
            stream.write(payload)
            stream.flush()
        else:  # redirected text stream (tests)
            sys.stdout.write(payload.decode("utf-8"))
            sys.stdout.flush()
        return 0
    print(f"signed: {policy.rel_path} {policy.sha256} by {args.reviewer}")
    print(
        f"signature: {entry['signer']} ({acceptance_policy.POLICY_SIGNATURE_NAMESPACE})"
    )
    print(f"ledger: {acceptance_policy.POLICY_LEDGER_REL}")
    return 0


def cmd_revoke_acceptance_policy(args: argparse.Namespace) -> int:
    """`ligature revoke-acceptance-policy --reviewer <human> --reason ...` (#291).

    The human-only withdrawal of one signed policy pin. It uses the same
    `ssh-keygen -Y` signature, fixed namespace and descriptor-anchored
    `allowed_signers` rules as `sign-acceptance-policy`; a declared
    automation identity is refused. The signed revocation becomes the latest
    ledger event for the path, so `load_policy` returns a policy with no rules
    (everything human-required) until a fresh human signature re-activates it.
    """
    workspace = Path(args.workspace).resolve()
    descriptor = load_project_descriptor(args.descriptor, workspace)
    policy_path = Path(args.policy) if args.policy else None
    if policy_path is not None and not policy_path.is_absolute():
        policy_path = workspace / policy_path
    try:
        policy, entry = acceptance_policy.revoke_policy(
            workspace,
            descriptor,
            reviewer=args.reviewer,
            reason=args.reason,
            policy_path=policy_path,
            revoked_at=args.revoked_at,
            signing_key=Path(args.signing_key) if args.signing_key else None,
            signature_path=Path(args.signature) if args.signature else None,
            allowed_signers_path=Path(args.allowed_signers) if args.allowed_signers else None,
            signer=args.signer,
            print_payload=args.print_signing_payload,
        )
    except AcceptanceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.print_signing_payload:
        print(f"revoked-at: {entry['revoked_at']}", file=sys.stderr)
        print(
            "pass the same --revoked-at "
            f"{entry['revoked_at']} when you submit the signature with --signature",
            file=sys.stderr,
        )
        payload = acceptance_policy.policy_revocation_signature_payload(entry)
        stream = getattr(sys.stdout, "buffer", None)
        if stream is not None:
            stream.write(payload)
            stream.flush()
        else:  # redirected text stream (tests)
            sys.stdout.write(payload.decode("utf-8"))
            sys.stdout.flush()
        return 0
    print(f"revoked: {policy.rel_path} {policy.sha256} by {args.reviewer}")
    print(f"reason: {entry['reason']}")
    print(f"ledger: {acceptance_policy.POLICY_LEDGER_REL}")
    print("effective policy: human-required for every artifact until a fresh signature")
    print("re-review list: run `ligature acceptance-audit`")
    return 0


def cmd_spot_check_approval(args: argparse.Namespace) -> int:
    """`ligature spot-check-approval --verification-id VR-... --batch-id B
    --decision ... --signing-key ...` (chainlink #291, signed by #293).

    A human-only, `ssh-keygen`-signed decision over a sampled agent approval.
    The row is bound to the sampling batch commitment, the policy acceptance
    event, the verification id and complete digest, and the artifact. A
    `confirm` lets a re-run of `approve-stage` proceed; a `reject` is terminal
    and puts every approval/grant under that policy hash on the
    `acceptance-audit` re-review list.
    """
    workspace = Path(args.workspace).resolve()
    descriptor = load_project_descriptor(args.descriptor, workspace)
    try:
        row = acceptance_policy.record_spot_check(
            workspace,
            descriptor,
            verification_id=args.verification_id,
            decision=args.decision,
            reviewer=args.reviewer,
            reviewed_at=args.reviewed_at,
            sampling_batch_id=args.batch_id,
            signing_key=Path(args.signing_key) if args.signing_key else None,
            signature_path=Path(args.signature) if args.signature else None,
            allowed_signers_path=Path(args.allowed_signers) if args.allowed_signers else None,
            signer=args.signer,
            print_payload=args.print_signing_payload,
        )
    except (AcceptanceError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.print_signing_payload:
        print(f"reviewed-at: {row['review']['reviewed_at']}", file=sys.stderr)
        print(
            "sign these bytes with `ssh-keygen -Y sign -n "
            f"{acceptance_policy.SPOT_CHECK_SIGNATURE_NAMESPACE}` and submit them with "
            "--signature (plus the same --reviewed-at)",
            file=sys.stderr,
        )
        payload = acceptance_policy.spot_check_signature_payload(row)
        stream = getattr(sys.stdout, "buffer", None)
        if stream is not None:
            stream.write(payload)
            stream.flush()
        else:
            sys.stdout.write(payload.decode("utf-8"))
            sys.stdout.flush()
        return 0
    if args.json:
        print(json.dumps(row, indent=2, sort_keys=True))
    else:
        print(
            f"spot-check: {row['decision']} {row['verification_id']} "
            f"by {args.reviewer} under {row['policy']['sha256']} "
            f"batch={row['sampling']['batch_id']}"
        )
        if row["decision"] == "reject":
            print(
                "re-review required: every approval and grant under this policy hash is listed "
                "by `ligature acceptance-audit`"
            )
    return 0


def cmd_spot_check_batch(args: argparse.Namespace) -> int:
    """`ligature spot-check-batch --stage open|seal|close` (chainlink #293).

    The human-controlled commit-reveal lifecycle shared by every sampled
    approval and low-tier call-site decision:

    * `open --secret-file F`: publish a signed commitment to a fresh 256-bit
      batch secret (the file holds 64 hex characters).
    * `seal --candidates FILE`: sign the frozen, ordered candidate manifest
      (a JSON array of verification ids, or `{"verification_ids": [...]}`).
    * `close --secret-file F`: reveal the secret in a signed event; the
      printed selection is `HMAC-SHA256(secret, candidate) < rate·2²⁵⁶`.

    No candidate has authority before closure, and an agent that can draft
    verifications cannot see or steer the selection.
    """
    workspace = Path(args.workspace).resolve()
    descriptor = load_project_descriptor(args.descriptor, workspace)
    policy_path = Path(args.policy) if args.policy else None
    if policy_path is not None and not policy_path.is_absolute():
        policy_path = workspace / policy_path
    signing = {
        "signing_key": Path(args.signing_key) if args.signing_key else None,
        "signature_path": Path(args.signature) if args.signature else None,
        "allowed_signers_path": Path(args.allowed_signers) if args.allowed_signers else None,
        "signer": args.signer,
        "reviewed_at": args.reviewed_at,
        "reviewer": args.reviewer,
    }
    try:
        if args.stage == "open":
            if not args.secret_file:
                raise AcceptanceError("spot-check-batch --stage open requires --secret-file")
            row = acceptance_policy.open_sampling_batch(
                workspace,
                descriptor,
                batch_id=args.batch_id,
                secret_path=Path(args.secret_file),
                policy_path=policy_path,
                **signing,
            )
            selected: list[dict] = []
        elif args.stage == "seal":
            if not args.candidates:
                raise AcceptanceError("spot-check-batch --stage seal requires --candidates")
            row = acceptance_policy.seal_sampling_batch(
                workspace,
                descriptor,
                batch_id=args.batch_id,
                candidates_path=Path(args.candidates),
                **signing,
            )
            selected = []
        else:
            if not args.secret_file:
                raise AcceptanceError("spot-check-batch --stage close requires --secret-file")
            row, selected = acceptance_policy.close_sampling_batch(
                workspace,
                descriptor,
                batch_id=args.batch_id,
                secret_path=Path(args.secret_file),
                **signing,
            )
    except (AcceptanceError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(
            json.dumps(
                {
                    "event": row,
                    "selected": [
                        {
                            "verification_id": candidate["verification_id"],
                            "artifact_path": candidate["artifact_path"],
                        }
                        for candidate in selected
                    ],
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        print(
            f"sampling batch {row['batch_id']} {row['event']}: sequence {row['sequence']} "
            f"by {row['reviewer']} ({row['signature_namespace']})"
        )
        if row["event"] == "open":
            print(
                f"commitment: {row['commitment']} rate={row['rate']:g}; keep the secret file "
                "private until close"
            )
        elif row["event"] == "seal":
            print(f"candidates sealed: {len(row['candidates'] or [])}")
        else:
            print(f"selected: {len(selected)} of {args.batch_id}")
            for candidate in selected:
                print(f"  {candidate['verification_id']} {candidate['artifact_path']}")
    return 0


def cmd_acceptance_audit(args: argparse.Namespace) -> int:
    """`ligature acceptance-audit [--policy PATH] [--json]` (chainlink #291).

    Read-only: lists every verifier-agent approval with its artifact hash,
    verifier identity, verification record id, policy hash, grant id and
    spot-check/revoked status, plus the verifier-agent grants and the
    re-review list. It writes nothing and approves nothing.
    """
    workspace = Path(args.workspace).resolve()
    descriptor = load_project_descriptor(args.descriptor, workspace)
    policy_path = Path(args.policy) if args.policy else None
    if policy_path is not None and not policy_path.is_absolute():
        policy_path = workspace / policy_path
    report = acceptance_policy.acceptance_audit(
        workspace, descriptor, policy_path=policy_path
    )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(
            f"acceptance audit: {len(report['approvals'])} approval(s), "
            f"{len(report['grants'])} verifier-agent grant(s)"
        )
        for row in report["approvals"]:
            artifact = row["artifact"]
            registration_text = ""
            if row.get("agent_registrations"):
                registrations = row["agent_registrations"]
                registration_text = (
                    f" registrations=author:{registrations.get('author')},"
                    f"verifier:{registrations.get('verifier')}"
                )
            print(
                f"  {row['approval_id']} {artifact['path']} "
                f"artifact={artifact['sha256']} verifier={row['verifier']} "
                f"verification={row['verification_id']} policy={row['policy_sha256']} "
                f"grant={row['grant_id']} spot-check={row['spot_check']} "
                f"revoked={'yes' if row['policy_revoked'] else 'no'}"
                f"{registration_text}"
            )
        for rev in report["revocations"]:
            print(
                f"  revoked policy {rev['policy_path']} {rev['policy_sha256']} by "
                f"{rev['reviewer']} at {rev['revoked_at']}: {rev['reason']}"
            )
        if report["re_review_required"]:
            print("re-review required:")
            for item in report["re_review_required"]:
                print(f"  {item['kind']} {item['id']} under {item['policy_sha256']}")
        for problem in report["problems"]:
            print(f"  problem: {problem}", file=sys.stderr)
    return 0 if report["ok"] else 1


def cmd_promote_evidence(args: argparse.Namespace) -> int:
    """`ligature promote-evidence <target>` (docs/cli-contract.md §1, §10):
    the mechanical promotion path for a staged evidence draft (chainlink
    #79). Evidence records carry no `review` block (plan.md §7.2's
    human-checkpoint list names evidence-conflict-resolution, not evidence
    itself), so they cannot go through `approve` -- review_checkpoint.
    approve() unconditionally injects a `review` block, which
    docs/evidence-schema.json's `additionalProperties: false` rejects.
    This is the tool-owned path that closes the Stage 0 dead end: it
    re-validates the staged `<target>.draft` (G1a/G1b) against the target
    path, atomically renames it to the target, and records the move in
    `ci/results/evidence_promotions.jsonl` -- so the `.draft` suffix never
    reaches the validator and no hand `mv` step is needed.

    No `--reviewer`: evidence is non-normative, so promotion is mechanical,
    not a human checkpoint. Refuses (exit 1) without writing anything if
    the draft is missing, unreadable, or fails G1a/G1b -- the draft is
    left intact for correction."""
    descriptor = load_project_descriptor(args.descriptor, args.workspace)
    _require_target_in_workspace(args.target, args.workspace, descriptor)
    if args.target.suffix != ".json" or args.target.resolve().parent != _evidence_dir_for(args.workspace):
        raise PipelineError(
            f"target {args.target} is not an evidence record at evidence/*.json "
            "(workspace-level) -- promote-evidence only promotes evidence drafts"
        )
    draft_path = draft_path_for(args.target)
    try:
        target_path = promote_evidence(draft_path, args.target, args.workspace)
    except EvidencePromotionError as e:
        raise PipelineError(str(e))
    print(f"promoted: {target_path}")
    return 0


def _report_verifier_refusal(
    exc: verifier_run.VerifierRunError, *, as_json: bool
) -> int:
    """Render one `run-verifier` refusal, with its structured next action."""
    if as_json:
        document = {
            "error": {
                "code": exc.code,
                "message": exc.message,
                "required_inputs": list(exc.required_inputs),
            }
        }
        if exc.next_action is not None:
            document["next_action"] = exc.next_action
        print(json.dumps(document, indent=2, sort_keys=True))
    else:
        print(f"error: {exc}", file=sys.stderr)
        _print_next_action(exc.next_action)
    return 2


def cmd_run_verifier(args: argparse.Namespace) -> int:
    """Resolve and execute one isolated verifier run (plan.md §8.6 step 3,
    chainlink #219). Each run gets its own Cargo target, proof/output,
    temporary and verifier-config roots; the lockfile, toolchain, package,
    target, feature set, invocation and input hashes are pinned in an atomic
    run record. `--check` revalidates a published record without running."""
    workspace = _require_workspace_root_exists(args.workspace)
    if args.check is not None:
        check_path = args.check if args.check.is_absolute() else workspace / args.check
        findings = verifier_run.validate_verifier_run(workspace, check_path)
        action = verifier_run.check_next_action(workspace, check_path)
        if getattr(args, "json", False):
            payload = {"valid": not findings, "errors": findings}
            if action is not None:
                payload["next_action"] = action
            print(json.dumps(payload, indent=2, sort_keys=True))
        elif findings:
            print(f"FAIL: {len(findings)} finding(s)")
            for finding in findings:
                print(f"  - {finding}")
            _print_next_action(action)
        else:
            print(f"OK: {args.check} is fresh and internally consistent")
        return 1 if findings else 0
    if not args.work_package:
        print(
            "error: --work-package is required unless --check is used",
            file=sys.stderr,
        )
        return 2
    descriptor = load_project_descriptor(args.descriptor, workspace)
    try:
        run = verifier_run.resolve_verifier_run(
            workspace,
            args.work_package,
            args.verifier,
            run_id=args.run_id,
            output_root=args.output_root,
            descriptor=descriptor,
            cargo=args.cargo,
            extra_args=tuple(args.extra_arg),
        )
        if args.fetch_cache:
            cache = verifier_run.fetch_cargo_cache(run, timeout=args.timeout)
            if getattr(args, "json", False):
                print(json.dumps(cache, indent=2, sort_keys=True))
            else:
                print(
                    f"fetched Cargo cache for {run.work_package} ({run.verifier}) "
                    f"at {cache['path']} ({cache['file_count']} file(s))"
                )
            return 0
        if args.dry_run:
            print(json.dumps(
                {
                    "work_package": run.work_package,
                    "verifier": run.verifier,
                    "run_id": run.run_id,
                    "run_root": _rel(run.run_root, workspace),
                    "command": list(run.command),
                    "environment": run.environment,
                    "configuration": {
                        "package": run.package,
                        "crate_dir": run.crate_dir,
                        "target": run.target,
                        "features": list(run.features),
                        "toolchain": run.toolchain,
                        "lockfile": run.lockfile,
                        "lockfile_sha256": run.lockfile_sha256,
                        "config_digest": run.config_digest,
                        "matrix_entry": run.matrix_entry,
                    },
                    "input_hashes": run.input_hashes,
                },
                indent=2,
                sort_keys=True,
            ))
            return 0
        record = verifier_run.execute_verifier_run(run, timeout=args.timeout)
    except verifier_run.VerifierRunError as exc:
        return _report_verifier_refusal(
            exc, as_json=bool(getattr(args, "json", False) or args.dry_run)
        )
    if getattr(args, "json", False):
        print(json.dumps(
            {
                "status": record["status"],
                "run_id": record["run_id"],
                "record": _rel(run.record_path, workspace),
                "reason": record.get("reason"),
            },
            indent=2,
            sort_keys=True,
        ))
    else:
        print(
            f"{record['status'].upper()}: {record['run_id']} "
            f"({record['work_package']}, {record['verifier']}) -> "
            f"{_rel(run.record_path, workspace)}"
        )
        if record.get("reason"):
            print(f"  reason: {record['reason']}")
    return 0 if record["status"] == "completed" else 1


def cmd_export_verifier_run(args: argparse.Namespace) -> int:
    """Export one published verifier run as a read-only version record (#256)."""
    if args.out is not None:
        print(verifier_run_export.OUT_UNSUPPORTED_MESSAGE, file=sys.stderr)
        return 2
    workspace = _require_workspace_root_exists(args.workspace)
    try:
        document = verifier_run_export.export_run(workspace, args.run)
    except verifier_run_export.ExportError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(document, indent=2, sort_keys=True))
    return 0


def cmd_check_verifier_run(args: argparse.Namespace) -> int:
    """Recompute one verifier run's evidence against a retained export (#256)."""
    workspace = _require_workspace_root_exists(args.workspace)
    expected = None
    try:
        if args.expected is not None:
            expected_path = (
                args.expected if args.expected.is_absolute() else workspace / args.expected
            )
            try:
                expected = json.loads(expected_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise verifier_run_export.ExportError(
                    f"{expected_path} is not readable JSON: {exc}"
                ) from exc
            if not isinstance(expected, dict):
                raise verifier_run_export.ExportError(
                    f"{expected_path} is not a JSON object"
                )
        report = verifier_run_export.check_run(workspace, args.run, expected)
    except verifier_run_export.ExportError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        sys.stdout.write(verifier_run_export.render_check(report))
    return 0 if report["overall"] == verifier_run_export.MATCH else 1


def cmd_record_assurance(args: argparse.Namespace) -> int:
    """`ligature record-assurance <work-package> --proof ...` or
    `--verus-json ... --verus-function ...` / `--kani-crate ... --kani-harness ...`
    / `--bridges-only`
    (docs/cli-contract.md §1, §10): assemble a work
    package's assurance report from the verifier's own proof certificates
    and write it to the manifest's `report.emit` path (chainlink #87) --
    the producer gate-g14's achieved side never had, which is why the
    date-creusot pilot reported all five obligations as "recorded no
    achieved assurance" with no command able to change it.

    The report is machine-assembled (see scripts/record_assurance.py's
    docstring for what is derived from where): Creusot reads each proof
    certificate; Verus reads official `--output-json` with a named function
    and exact Ligature proof note for each obligation; Kani 0.68 resolves the
    bare manifest function to one fully qualified identity, reruns that exact
    harness, and G14 repeats the resolution and run against current Rust inputs.
    A package with no provided guarantees can use `--bridges-only`, which
    requires a clean G9 validation and includes only its required passing
    bridge records. `--external-result` ingests a project-declared
    external-<name> tool result (chainlink #171), binding it to the
    descriptor's pinned tool identity and the current Rust source snapshot;
    G14 re-reads that binding, and external evidence can never satisfy a
    deductive claim or a deductive/bounded closure kind.

    Exit codes per docs/exit-code-contract.md: 0 recorded; 1 the evidence
    does not establish the obligation (stuck subgoals, a certificate older
    than the Coma program it certifies, a record satisfies() would refuse);
    2 invalid input (a malformed proof mapping, a manifest not where
    gate-g14 reads it, or an input that is not recognized verifier output).
    Nothing is written on any non-zero exit."""
    try:
        outcome = record_assurance(
            args.workspace,
            args.work_package,
            args.proof,
            args.verus_json,
            args.verus_function,
            args.kani_harness,
            args.kani_crate,
            args.bridges_only,
            args.descriptor,
            args.external_result,
            args.verus_input_domain,
            args.verus_input_domain_declared_by,
        )
    except RecordAssuranceError as e:
        print(f"error: {e}", file=sys.stderr)
        _print_next_action(getattr(e, "next_action", None))
        return e.exit_code
    if outcome.replaced == "feature-ledger":
        print(
            f"warning: {outcome.report_relative} held a generated feature ledger, which was "
            f"replaced by this work package's assurance report -- {LEDGER_COLLISION_NOTE}",
            file=sys.stderr,
        )
    if args.bridges_only:
        print(
            f"recorded bridge-only assurance: {outcome.report_relative} "
            f"(work package {outcome.work_package})"
        )
    else:
        print(f"recorded assurance: {outcome.report_relative} (work package {outcome.work_package})")
    for entry in outcome.recorded:
        if any(
            getattr(certificate, "evidence_format", "") == "external-result"
            for certificate in entry.certificates
        ):
            print(
                f"  {entry.obligation_id}: {entry.evidence_kind} supported -- external observation "
                f"<- {', '.join(entry.targets)}"
            )
        else:
            print(
                f"  {entry.obligation_id}: {entry.evidence_kind} supported -- {entry.goals} proved "
                f"goal(s) <- {', '.join(entry.targets)}"
            )
    for warning in outcome.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    for obligation_id, reasons in outcome.scope_warnings.items():
        print(
            f"warning: {obligation_id}: Kani result was recorded at its bounded harness scope, "
            "but it does not meet the manifest's minimum_scope; G14 will keep this guarantee "
            "unmet: " + "; ".join(reasons),
            file=sys.stderr,
        )
    if outcome.preserved_obligation_records:
        print(
            f"  preserved {outcome.preserved_obligation_records} existing obligation record(s) "
            "this run did not record"
        )
    if outcome.bridge_records:
        print(f"  bridge_records: {outcome.bridge_records} (from the checks that ran)")
    return 0


def cmd_version(args: argparse.Namespace) -> int:
    """`ligature version [--verify]` (docs/cli-contract.md §1, §10):
    report the product version and the executable's own build identity.
    With `--verify`, recompute the packaged content hash, check it against
    the embedded attestation, and check the interpreter/platform contract --
    failing closed (non-zero) on an unattested or mismatched adjudicator."""
    info = adjudicator.current_identity()
    sys.stdout.write(adjudicator.render_identity_text(info, show_schemas=args.verify))
    if not args.verify:
        return 0
    if not adjudicator.identity_ok(info):
        print(
            "FAIL: the executable could not verify its own attested identity "
            "(see the errors above)",
            file=sys.stderr,
        )
        return 1
    print("OK: executable identity verified against its embedded build attestation")
    return 0


def cmd_toolchain(args: argparse.Namespace) -> int:
    """Inspect the tested compatibility matrix and resolve reproducible
    per-project-root Nix toolchains (chainlink #174).

    Read-only: `list`/`show` print the matrix, `plan` resolves a selection
    to exact pins + lock identity, `lock` prints the lockable document, and
    `check` compares descriptor selections (and optional committed
    flake.lock files) against the matrix. Nothing here writes a workspace
    file or runs Nix.
    """
    action = args.toolchain_action
    try:
        matrix = verifier_matrix.load_matrix()
    except verifier_matrix.MatrixError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    try:
        if action == "list":
            summary = verifier_matrix.matrix_summary(matrix)
            if args.json:
                sys.stdout.write(json.dumps(summary, indent=2, sort_keys=True) + "\n")
            else:
                sys.stdout.write(
                    verifier_matrix.render_summary(summary, indent="", verbose=args.verbose)
                )
            return 0

        if action == "show":
            entry = verifier_matrix.entries_by_id(matrix).get(args.entry_id)
            if entry is None:
                print(
                    f"error: unknown compatibility-matrix entry {args.entry_id!r}; "
                    "run `ligature toolchain list`",
                    file=sys.stderr,
                )
                return 2
            if args.json:
                payload = {
                    "format": "ligature.toolchain-entry.v1",
                    "matrix": {
                        "format": matrix["format"],
                        "matrix_version": matrix["matrix_version"],
                        "sha256": verifier_matrix.matrix_sha256(),
                    },
                    "entry": entry,
                }
                sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
            else:
                sys.stdout.write(toolchain.render_entry_text(entry))
            return 0

        if action == "check":
            descriptor = load_project_descriptor(args.descriptor, args.workspace)
            errors = toolchain.selection_errors(descriptor, args.workspace, matrix)
            errors.extend(verifier_matrix.evidence_errors(matrix))
            declared = toolchain.selections(descriptor)
            if args.json:
                replacement_error = next(
                    (error for error in errors if "supported replacement entries for " in error),
                    None,
                )
                action = (
                    next_action.make_next_action(
                        kind="human-decision",
                        description="Review and update the protected toolchain selection using one of the supported matrix entries.",
                        missing=replacement_error,
                        supplied_by="human",
                    )
                    if replacement_error
                    else None
                )
                payload = {
                    "format": "ligature.toolchain-check.v1",
                    "matrix": verifier_matrix.matrix_summary(matrix),
                    "state": "invalid" if errors else "ok",
                    "selection_count": len(declared),
                    "selections": declared,
                    "errors": errors,
                    "next_action": action,
                }
                sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
            else:
                sys.stdout.write(
                    f"Ligature {adjudicator.PRODUCT_VERSION} toolchain check\n"
                    f"  matrix: {matrix['format']} {matrix['matrix_version']} "
                    f"({verifier_matrix.matrix_sha256()})\n"
                    f"  selections: {len(declared)}\n"
                )
                for selection in declared:
                    sys.stdout.write(
                        f"    {selection.get('project_root')}: {selection.get('verifier')} "
                        f"-> {selection.get('matrix_entry')}\n"
                    )
                if errors:
                    for error in errors:
                        sys.stdout.write(f"  error: {error}\n")
                    sys.stdout.write(f"toolchains: {len(errors)} problem(s)\n")
                else:
                    sys.stdout.write("toolchains: ok\n")
            return 1 if errors else 0

        if action in ("plan", "lock"):
            descriptor = None
            if args.entry is None:
                descriptor = load_project_descriptor(args.descriptor, args.workspace)
            entry, _ = toolchain.resolve_entry(
                descriptor,
                args.workspace,
                project_root=args.root,
                verifier=args.verifier,
                entry_id=args.entry,
                matrix=matrix,
            )
            if action == "lock":
                payload = toolchain.lock_document(entry)
                sys.stdout.write(toolchain.render_lock_text(payload))
                return 0
            payload = toolchain.plan_document(entry, args.root, matrix)
            if args.json:
                sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
            else:
                sys.stdout.write(toolchain.render_plan_text(payload))
            return 0

        raise AssertionError(f"unknown toolchain action {action!r}")  # pragma: no cover
    except (PipelineError, toolchain.ToolchainError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


def cmd_schema(args: argparse.Namespace) -> int:
    """List, inspect, or export JSON Schemas shipped in this Ligature build."""
    if args.schema_action == "list":
        sys.stdout.write(render_schema_list(as_json=args.json))
    elif args.schema_action == "show":
        sys.stdout.write(render_schema(args.name, as_json=args.json))
    elif args.schema_action == "export":
        sys.stdout.write(export_schema(args.name, args.output))
    else:  # pragma: no cover - argparse constrains the action
        raise AssertionError(f"unknown schema action {args.schema_action!r}")
    return 0


def cmd_contract(args: argparse.Namespace) -> int:
    """Print the CLI contract bundled in this build (#167)."""
    contract_path = resources.resource_path("docs", "cli-contract.md")
    raw = contract_path.read_bytes()
    contract = raw.decode("utf-8")
    match = re.search(r"(?m)^# Ligature CLI contract — grammar (v[0-9.]+)$", contract)
    if match is None:
        raise PipelineError("the bundled CLI contract has no recognized grammar version")
    if args.json:
        document = {
            "format": "ligature.cli-contract.v1",
            "grammar_version": match.group(1),
            "sha256": "sha256:" + hashlib.sha256(raw).hexdigest(),
            "contract": contract,
        }
        sys.stdout.write(canonical_json(document))
    else:
        sys.stdout.write(contract)
    return 0


def cmd_doctor_acceptance(args: argparse.Namespace) -> int:
    """`ligature doctor acceptance [--strict]` (chainlink #285).

    Report the deployment preconditions the verifier-agent lane assumes:
    writable policy/descriptor/ledger paths, same-user verification records,
    and SSH_AUTH_SOCK exposure. `--strict` turns any finding into exit 1;
    without it the report is informational and exits 0.
    """
    workspace = Path(args.workspace).resolve()
    descriptor_path = Path(args.descriptor) if args.descriptor else workspace / "project-descriptor.json"
    try:
        descriptor = load_project_descriptor(args.descriptor, workspace)
    except PipelineError as exc:
        # Chainlink #288: doctor is the place that explains a broken trust
        # anchor. The descriptor schema rejects a malformed
        # acceptance_allowed_signers_sha256 before we get here. Chainlink #289:
        # do not fall back to the raw document (which would hide every other
        # descriptor error) and do not branch on the exception prose. Re-validate
        # a copy with the anchor neutralised; only the anchor may be broken,
        # and any other error is surfaced instead of masked.
        anchor_field = acceptance_policy.POLICY_SIGNERS_ANCHOR_FIELD
        try:
            raw = json.loads(descriptor_path.read_text())
        except (OSError, json.JSONDecodeError):
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if not isinstance(raw, dict) or not isinstance(raw.get("write_set"), dict):
            print(f"error: {exc}", file=sys.stderr)
            return 2
        neutral = json.loads(json.dumps(raw))
        neutral["write_set"][anchor_field] = "sha256:" + "0" * 64
        with tempfile.TemporaryDirectory() as raw_dir:
            neutral_path = Path(raw_dir) / descriptor_path.name
            neutral_path.write_text(json.dumps(neutral))
            try:
                load_project_descriptor(neutral_path, workspace)
            except PipelineError as rest_error:
                # The anchor was not the (only) problem: report the error with
                # the real descriptor path, not the deleted temp copy.
                print(f"error: {str(rest_error).replace(str(neutral_path), str(descriptor_path))}", file=sys.stderr)
                return 2
        descriptor = raw
    policy_path = Path(args.policy) if args.policy else None
    if policy_path is not None and not policy_path.is_absolute():
        policy_path = workspace / policy_path
    report = acceptance_policy.acceptance_doctor(
        workspace,
        descriptor,
        descriptor_path,
        policy_path=policy_path,
        strict=args.strict,
        role=args.role,
    )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
        return 1 if args.strict and report["findings"] else 0

    print("Acceptance separation:")
    identity = report["effective_identity"]
    print(f"  effective identity: uid {identity['uid']} ({identity['username']})")
    print(f"  separation-mode: {report['separation_mode']} {report['separation_mode_note']}")
    print(
        "  ssh-keygen: "
        + (report["ssh_keygen"] or "MISSING -- signing/verification fail closed")
        + f" (namespace {report['signature_namespace']})"
    )
    print(
        "  SSH_AUTH_SOCK: "
        + (f"VISIBLE ({report['ssh_auth_sock']})" if report["ssh_auth_sock"] else "not visible")
        + " (signing-key exposure: "
        + ("EXPOSED" if report["signing_key_exposure"]["exposed"] else "not exposed")
        + ")"
    )
    print("  files:")
    for item in report["files"]:
        print(f"    - {item['role']}: {item['path']} ({item['state']})")
    verification = report["verification"]
    print(f"  verification records: {verification['checked']} readable")
    for run in verification["same_user"]:
        print(
            f"    - same-user: {run['verification_id']} ({run['artifact']}, uid {run['uid']})"
        )
    for run in verification.get("legacy", []):
        print(
            f"    - legacy (needs re-verify): {run['verification_id']} ({run['artifact']})"
        )
    for problem in verification["problems"]:
        print(f"    - unusable: {problem}")
    role_report = report.get("role")
    if role_report is not None:
        print(
            f"  role: {role_report['name']} (effective uid {role_report['effective_uid']}, "
            f"lane {role_report['lane']}, separation-mode {role_report['separation_mode']})"
        )
        for requirement, label in (("must_write", "must write"), ("must_not_write", "must not write")):
            for row in role_report[requirement]:
                print(f"    - {label}: {row['path']} ({row['key']}, {row['state']})")
        print(f"  host integrity: NOT PROVEN -- {role_report['host_integrity']['note']}")
    registrations = report.get("registrations") or {}
    print(
        f"  agent registrations: {registrations.get('checked', 0)} readable"
    )
    for row in registrations.get("unregistered") or []:
        print(
            f"    - unregistered: {row['verification_id']} ({row['artifact']}, {row['code']})"
        )
    for row in registrations.get("role_mismatched") or []:
        print(
            f"    - role-mismatched: {row['verification_id']} ({row['artifact']}, {row['code']})"
        )
    for row in registrations.get("identity_conflicts") or []:
        print(
            f"    - identity conflict: {row['verification_id']} ({row['artifact']}, {row['code']})"
        )
    for row in registrations.get("record_failures") or []:
        print(
            f"    - record failure: {row['verification_id']} ({row['artifact']}, {row['code']})"
        )
    for row in registrations.get("without_activity") or []:
        print(
            f"    - without activity: {row['registration_id']} "
            f"({row['role']} {row['identity']} run {row['run_id']})"
        )
    for problem in registrations.get("problems") or []:
        print(f"    - unusable registration: {problem}")
    if report["findings"]:
        print(f"  findings: {len(report['findings'])}")
        for finding in report["findings"]:
            print(f"    - {finding['message']}")
    else:
        print("  findings: none")
    if args.strict and report["findings"]:
        print("acceptance separation: FAIL")
        return 1
    print("acceptance separation: ok" if not report["findings"] else "acceptance separation: review")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    """The capability manifest (docs/cli-contract.md §8). This used to be
    `status`'s body; it moved here when #56 rewired `status` to the real
    project-state query, per §8's own resolution that the capability text
    becomes `doctor`'s content rather than disappearing or being reused
    under the bare `status` name."""
    if getattr(args, "section", None) == "acceptance":
        return cmd_doctor_acceptance(args)
    if getattr(args, "role", None) is not None:
        print("error: --role applies to `ligature doctor acceptance` only", file=sys.stderr)
        return 2
    print(
        "Implemented: draft (Stage 0/3), approve (checkpoint), "
        "approve-pair (transactional interaction + protocol-debt checkpoint), "
        "approve-exemption-pair (transactional interaction + exemption checkpoint, R2's exemption bootstrap), "
        "validate (Stage 4 G1a/G1b/G2+), "
        "validate-interaction (Stage 4 G1a/G1b + computed eligibility + G15 + R2), "
        "validate-exemption (Stage 4 G1a/G1b naming + G2 interaction cross-reference), "
        "validate-protocol-debt (Stage 4 G1a/G1b + interaction cross-reference), "
        "validate-bridge (Stage 4 G1a/G1b/G2 over bridge specifications, chainlink #22), "
        "validate-evidence (Stage 4 G1a/G1b, workspace-level), "
        "validate-conflict-resolution (Stage 4 G1a/G1b/G11, workspace-level), "
        "validate-work-package (Stage 7 schema + §10.1, standalone), "
        f"generate-work-package ({WORK_PACKAGE_GENERATION_CAPABILITY}, chainlink #122/#134), "
        "validate-promotion (Stage 4.5 schema + §7.1, standalone), "
        "accept-promotion (Stage 4.5's own generator, chainlink #45), "
        "extract-c-static (Stage 8A's coarse syntactic C_static extractor, chainlink #24), "
        "validate-callsites (Stage 8A G1a/G1b over C_static reports, workspace-level), "
        "gate-r1-g16 (Stage 8A R1 reconciliation + G16 risk-tiered unresolved policy; "
        "exit 3 means a human risk decision is outstanding), "
        "render-witness (dispatch a canonical result through the renderer contract, chainlink #28), "
        "validate-witness (G1a/G1b/G2 over witness specs + canonical results, chainlink #27), "
        "validate-gold-set (G1a/G1b over human gold sets, chainlink #26), "
        "measure-gold-set (precision/recall/omission against a human gold set, chainlink #26), "
        "check-bridges (Stage 8A bridge harness generation + verifier dispatch, chainlink #47), "
        "gate-g9 (Stage 8A bridge-check verification against a recompilation of the promoted bridge), "
        "validate-closure (Stage 8C G1a/G1b + G17 over closure profiles and degradation records), "
        "gate-g14 (Stage 8C release closure over the transitive assurance graph, per cluster, "
        "with the CG6 well-foundedness discharge, chainlink #25), "
        "gate-g18 (Stage 4 witness coverage over the declared witness_required feature set, "
        "chainlink #29), "
        "gate-g19 (Stage 8A/CI witness determinism: regenerate, compare value_hash, never "
        "render_hash, chainlink #30), "
        "gate-g20 (Stage 4.5 degeneracy: must-vary vs constant, fixture-family/coverage_region "
        "consistency, warn -- block at promotion if unresolved, chainlink #31), "
        "generate-feature-ledger (Stage 4.5 generated projection over G18/G19/G20, "
        "implementation_observed vs assurance_status never merged, chainlink #34), "
        "generate-contact-sheet (Stage 4.5 review surface with the ∃-witness evidence banner, "
        "traffic-light witness/determinism/degeneracy columns kept visually distinct from a "
        "never-green assurance_status/closure_kind column, chainlink #32), "
        "select-pilot-cluster (plan.md §14 mechanized, verifier-agnostic first-pilot-cluster "
        "ranking, chainlink #4), "
        "write-set-check (read-only write-set conformance: files outside allowed_roots and "
        "inside protected_roots relative to the project descriptor, chainlink #77), "
        "accept-policy (record a reviewed change to the normative reliance-policy document, "
        "stamping its `Policy version:` marker with --version while the template placeholder is "
        "still in place -- chainlink #78, #113), "
        "accept-fixture-value (record a hash-bound human decision to retain a legitimate "
        "descriptor example value -- chainlink #145), "
        "promote-evidence (mechanically promote a staged evidence draft to its target and record "
        "the move -- the Stage 0 promotion path approve() cannot provide, chainlink #79), "
        "record-assurance (assemble a work package's assurance report from verifier proof "
        "certificates -- the achieved side gate-g14 reads, chainlink #87), "
        "scaffold-crate (deterministic Cargo.toml + canonical src skeleton for a missing "
        "declared crate of a port-mode project, the manifest write authorized by an "
        "issue-scoped grant -- chainlink #115)"
    )
    print("Not yet implemented:")
    for stage, ref in NOT_YET_IMPLEMENTED.items():
        print(f"  - {stage}: {ref}")
    print("Installation:")
    try:
        report = inspect_installation(
            args.workspace,
            # chainlink #109: `--descriptor` is a global flag every other
            # command honours, and doctor was the one that accepted it and
            # ignored it -- it resolved the descriptor from the installation
            # manifest instead, so `--descriptor <invalid>.json doctor`
            # printed `schema: valid` about a file it never opened while
            # `status`/`check`/`write-set-check` all failed closed on that
            # same file. Forward the flag only when it was actually
            # supplied; main()'s filled-in default is not an operator's
            # choice, and passing that would make a never-initialized
            # workspace fail closed on a descriptor file it never had.
            descriptor=args.descriptor if args.descriptor_supplied else None,
        )
    except InstallError as e:
        print(f"  error: {e}")
        return 1
    for line in render_installation_report(report).splitlines():
        print(f"  {line}")
    print("Executable attestation:")
    info = adjudicator.current_identity()
    for line in adjudicator.render_identity_text(info, show_schemas=True).splitlines():
        print(f"  {line}")
    pin = inspect_adjudicator_pin(args.workspace)
    detail = f" -- {pin['details']}" if pin.get("details") else ""
    print(f"  adjudicator pin: {pin['state']}{detail}")
    # Fail closed on the user-owned project descriptor (chainlink #74): the
    # states `check` reports `invalid_input` for -- schema-invalid, absent,
    # or unreadable -- make `doctor` exit 2, the exit-code contract's
    # invalid-input code, so a workspace the pipeline cannot check is never
    # reported as a healthy, current installation. Checked first per
    # docs/exit-code-contract.md's precedence: invalid input outranks every
    # other condition. The descriptor is `report.descriptor_gate` -- the one
    # `--descriptor` named when it overrides the installed descriptor
    # (#109), else the installed descriptor -- so the gate is never
    # evaluated against a file the operator did not ask about.
    gate = report.descriptor_gate
    if gate is not None and gate.state in (
        "invalid",
        "absent",
        "unreadable",
    ):
        return 2
    # Toolchain selections are part of the versioned workspace contract
    # (#174): a descriptor that names an unknown, unverified, pair-mismatched
    # or lock-mismatched entry is a blocking doctor state, not a note.
    print("Toolchain selections:")
    try:
        descriptor = load_project_descriptor(args.descriptor, args.workspace)
    except PipelineError:
        descriptor = None
    if descriptor is None:
        print("  not checked -- no valid project descriptor")
    else:
        declared = toolchain.selections(descriptor)
        if not declared:
            print("  none declared")
        else:
            errors = toolchain.selection_errors(descriptor, args.workspace)
            for selection in declared:
                print(
                    f"  {selection.get('project_root')}: {selection.get('verifier')} "
                    f"-> {selection.get('matrix_entry')}"
                )
            if errors:
                for error in errors:
                    print(f"  error: {error}")
                return 1
            print("  toolchains: ok")
    # chainlink #245: the project's own used verifiers must be present and
    # report exactly a supported matrix version. Only declared uses are
    # required -- a project that does not use Verus is never blocked for
    # lacking cargo-verus. An absent or unsupported verifier is a blocking
    # doctor state; #251 keeps printing the later sections and returns 1 at
    # the end, and the summary never says "ok" for a non-ok observation (a
    # manifest-only absence is reported, just not required).
    print("Verifier versions:")
    verifier_blocking = False
    if descriptor is None:
        print("  not checked -- no valid project descriptor")
    else:
        try:
            verifier_observations = verifier_pins.evaluate_verifiers(
                args.workspace, descriptor
            )
        except verifier_matrix.MatrixError as exc:
            print(f"  error: {exc}")
            verifier_blocking = True
        else:
            if not verifier_observations:
                print("  none in use")
            else:
                for observation in verifier_observations:
                    suffix = "" if observation.enforced else " (not required: no local verifier declared)"
                    print(
                        f"  {observation.verifier}: {observation.state} "
                        f"-- {observation.message}{suffix}"
                    )
                not_ok = [
                    observation for observation in verifier_observations if not observation.ok
                ]
                blocking = [observation for observation in not_ok if observation.enforced]
                if not_ok:
                    required = f"{len(blocking)} blocking" if blocking else "none blocking"
                    print(
                        f"  verifier versions: {len(not_ok)} not ok ({required})"
                    )
                    verifier_blocking = bool(blocking)
                else:
                    print("  verifier versions: ok")
    # chainlink #222: a work-package manifest whose functions[] first segment
    # names no descriptor crate directory cannot be resolved by run-verifier at
    # all. Report it here, with the fix, instead of letting Stage 8 discover it
    # (the swisstable-verus ControlBytes::is_empty case).
    print("Work-package manifests:")
    manifest_blocking = False
    if descriptor is None:
        print("  not checked -- no valid project descriptor")
    else:
        declared = ", ".join(sorted(crate_directories_by_identifier(descriptor))) or "none"
        manifest_dir = args.workspace / "ci" / "manifest"
        checked = 0
        unresolved_rows: list[str] = []
        if manifest_dir.is_dir():
            for manifest_path in sorted(manifest_dir.glob("*.json")):
                if manifest_path.name == "installation.json":
                    continue
                try:
                    manifest_data = json.loads(manifest_path.read_text())
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if not isinstance(manifest_data, dict) or not isinstance(
                    manifest_data.get("functions"), list
                ):
                    continue
                checked += 1
                for function, identifier in unresolved_manifest_crate_identifiers(
                    manifest_data, descriptor
                ):
                    unresolved_rows.append(
                        f"{manifest_path.name}: functions[] entry {function!r} names "
                        f"crate identifier {identifier!r}, but no project-descriptor "
                        f"crates[].crate_dir normalizes to it (declared identifiers: "
                        f"{declared}); prefix the function with the crate/package "
                        "identifier (for example "
                        "'swisstable_verus_core::ControlBytes::is_empty' for crate_dir "
                        "'rust/swisstable-verus-core') or declare the crate in "
                        "project-descriptor.json and regenerate the manifest with "
                        "generate-work-package"
                    )
        if unresolved_rows:
            for row in unresolved_rows:
                print(f"  error: {row}")
            print(
                f"  functions: {len(unresolved_rows)} unresolved crate identifier(s) "
                f"in {checked} manifest(s)"
            )
            manifest_blocking = True
        elif checked:
            print(f"  {checked} checked; functions: ok")
        else:
            print("  none")
    print("Crate build profiles:")
    if descriptor is None:
        print("  not checked -- no valid project descriptor")
    else:
        try:
            profile_events = configure_crate_profile.profile_audit_events(args.workspace)
            if not profile_events:
                print("  none recorded")
            else:
                latest = {}
                for row in profile_events:
                    latest[(row.get("crate"), row.get("profile"))] = row
                for (crate, profile), row in sorted(latest.items(), key=lambda item: (str(item[0][0]), str(item[0][1]))):
                    print(f"  {crate}: {profile} -> {row.get('matrix_entry', 'cargo-verus')}")
                errors = configure_crate_profile.profile_build_file_errors(args.workspace, descriptor)
                if errors:
                    for error in errors:
                        print(f"  error: {error}")
                    return 1
                print("  build files: ok")
        except configure_crate_profile.CrateProfileError as exc:
            print(f"  error: {exc}")
            return 1
    if info.get("verifier_matrix_error") or info.get("matrix_evidence_errors"):
        return 1
    if info["kind"] == "zipapp" and not adjudicator.identity_ok(info):
        return 1
    if pin["state"] in ("mismatch", "unattested"):
        return 1
    if report.status in ("conflict", "drifted", "incompatible"):
        return 1
    # chainlink #113: a normative user-owned document whose `Policy version:`
    # marker is still the template's placeholder. `installation: current`
    # above is true and stays true -- nothing drifted and nothing conflicted
    # -- but the document cannot yield the `policy_version` every Stage 4.5
    # promotion receipt carries, so `accept-promotion` refuses the whole
    # promotion before it writes anything, and `accept-policy` (the command
    # that exists to accept this document) refused it too. A workspace in
    # that state cannot finish the pipeline, so doctor exits 1 with the
    # remedy named on the document's own inventory line rather than listing
    # the file as merely user-owned.
    if report.policy_markers:
        return 1
    if verifier_blocking or manifest_blocking:
        return 1
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    """`ligature init --mode greenfield|port`: install the mode-correct
    descriptor, policy/schema/prompt templates, and the versioned
    `.codex/skills/ligature/SKILL.md`, atomically and idempotently.

    The reliance policy installs as a template with its
    `Policy version:` marker still a placeholder, so the report says so on
    the document's own line and names the command that stamps it
    (chainlink #113). `init` still exits 0: nothing conflicted and nothing
    drifted -- `doctor` and `check` are what make the unfilled marker
    blocking."""
    name = args.name or default_project_name(args.workspace)
    descriptor_rel = _descriptor_relative_to_workspace(args.workspace, args.descriptor)
    try:
        report = init_workspace(args.workspace, args.mode, name, descriptor_rel)
    except InstallError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    sys.stdout.write(render_installation_report(report))
    print(f"ownership manifest: {MANIFEST_RELATIVE_PATH}")
    # chainlink #78: a drifted normative user-owned document (the reliance
    # policy) makes the rerun report `installation: drifted` and exit 1 --
    # the same non-zero signal `doctor`/`migrate` give -- while still
    # writing nothing over the user-owned file. `accept-policy` is the
    # explicit path that records a reviewed change.
    return 1 if report.conflicts or report.status in ("conflict", "drifted") else 0


def cmd_migrate(args: argparse.Namespace) -> int:
    """Recover from managed-file conflicts and version skew (chainlink
    #58). Read-only unless `--upgrade`, `--prune`, or `--force <path>` is
    given. With `--assumptions`, instead migrates legacy composite
    assumption_refs to registry IDs (chainlink #59 phase C): dry-run by
    default, `--apply --reviewer <name>` to rewrite generated work-package
    manifests only -- never a reviewed boundary contract's own content."""
    if getattr(args, "assumptions", False):
        try:
            migration = migrate_assumption_refs(
                args.workspace, apply=args.apply, reviewer=args.reviewer
            )
        except RegistryError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        sys.stdout.write(render_migration_text(migration))
        return 1 if migration.unresolved else 0
    try:
        report = migrate_installation(
            args.workspace,
            upgrade=args.upgrade,
            prune=args.prune,
            force=tuple(args.force or ()),
        )
    except InstallError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        # chainlink #117: the machine-readable audit result (old/new
        # version, changed paths, hashes, required human action).
        sys.stdout.write(canonical_json(report.audit or {"action": "migrate", "result": report.status}))
    else:
        sys.stdout.write(render_installation_report(report))
    # chainlink #175: an upgrade that wrote successfully but left a
    # post-upgrade validation finding (invalid user-owned descriptor,
    # work-package manifest, or concept spec) is a fail-closed result, not
    # a failed write -- the audit distinguishes the two. See
    # docs/exit-code-contract.md.
    post_upgrade = (report.audit or {}).get("post_upgrade_validation") or {}
    post_upgrade_findings = post_upgrade.get("state") == "findings"
    return (
        1
        if report.status in ("conflict", "drifted", "incompatible")
        or post_upgrade_findings
        else 0
    )


def _descriptor_relative_to_workspace(workspace: Path, descriptor: Path) -> str:
    resolved = descriptor if descriptor.is_absolute() else (workspace / descriptor)
    try:
        return resolved.resolve().relative_to(Path(workspace).resolve()).as_posix()
    except ValueError as exc:
        raise PipelineError("--descriptor must point inside --workspace") from exc


def cmd_status(args: argparse.Namespace) -> int:
    """Real project state (docs/cli-contract.md §8, schemas/project-state.schema.json).

    `--issue N` (chainlink #114) scopes the write-set state to one issue's
    write grants; all three read-only surfaces take the same flag and mean
    the same thing, so none of them can report a different write-set verdict
    about the same workspace and the same run. Kani is not rerun unless
    --revalidate is present; recorded source and harness hashes are still
    checked in the default mode."""
    document = build_project_state(
        args.workspace,
        args.descriptor,
        issue=args.issue,
        revalidate_kani=args.revalidate,
    )
    if args.json:
        sys.stdout.write(canonical_json(document))
    else:
        sys.stdout.write(render_status_text(document))
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    """Consolidated read-only gate run + one recommended next action
    (docs/cli-contract.md §7, schemas/consolidated-check.schema.json).

    `--issue N` (chainlink #114) scopes the write-set finding's write grants
    to that issue, exactly as `write-set-check --issue N` and
    `status --issue N` do."""
    document = build_consolidated_check(
        args.workspace,
        args.descriptor,
        issue=args.issue,
        revalidate_kani=not getattr(args, "no_revalidate", False),
    )
    if args.json:
        sys.stdout.write(canonical_json(document))
    elif args.next:
        sys.stdout.write(render_next_action_text(document))
    else:
        sys.stdout.write(render_check_text(document))
    return document["result"]["exit_code"]


def cmd_write_set_check(args: argparse.Namespace) -> int:
    """`ligature write-set-check [--json] [--issue N]` (docs/cli-contract.md
    §8, §10): the descriptor's write_set evaluated against the workspace's
    actual files (chainlink #77) -- the enforcement boundary made
    machine-checked rather than merely declared, with `protected_roots`
    enforced as the violation class it always was meant to be (#103) and a
    sanctioned protected write honorable only through an active issue-scoped
    write grant (#114). Read-only: walks the workspace, reads the ownership
    manifest and the grant ledger, writes nothing.

    Exit codes follow docs/exit-code-contract.md: 0 clean, 1 violations
    (out-of-set files, writes into a protected root with no active grant, or
    a vacuous declaration -- the same blocking-findings code `check` reports
    them under), 2 no valid project descriptor (the write set cannot be
    evaluated)."""
    descriptor_path = args.descriptor or (args.workspace / "project-descriptor.json")
    descriptor: dict | None = None
    descriptor_state = "absent"
    if descriptor_path.is_file():
        try:
            descriptor = load_project_descriptor(descriptor_path, args.workspace)
            descriptor_state = "present-valid"
        except PipelineError as e:
            # pipeline.py's load_project_descriptor wrapper re-raises the
            # schema diagnostics as PipelineError (main()'s own handling
            # doesn't need a second exception type) -- catch that here so
            # the command reports the invalid descriptor as data (state
            # `unknown`, exit 2) rather than crashing.
            print(f"error: {e}", file=sys.stderr)
            descriptor_state = "present-invalid"
        except OSError as e:
            print(f"error: cannot read project descriptor {descriptor_path}: {e}", file=sys.stderr)
            descriptor_state = "unknown"
    report = write_set.check_write_set(
        args.workspace, descriptor, descriptor_path, issue=args.issue
    )

    if args.json:
        descriptor_rel = (
            _rel(descriptor_path, args.workspace) if descriptor_path.is_absolute() else str(descriptor_path)
        )
        document = {
            "schema_version": "1.0",
            "mutated_workspace": False,
            "descriptor": {"state": descriptor_state, "path": descriptor_rel},
            "write_set": {
                "state": report.state,
                "details": report.details,
                "violations": [
                    {"path": violation.path, "reason": violation.reason, "kind": violation.kind}
                    for violation in report.violations
                ],
                "protected_unvouched": list(report.protected_unvouched),
                "protected_surface": [
                    {
                        "pattern": entry.pattern,
                        "files": entry.files,
                        "violations": entry.violations,
                        "unattributed": entry.unattributed,
                        "authorized": entry.authorized,
                    }
                    for entry in report.protected_surface
                ],
                "authorized_writes": [entry.as_dict() for entry in report.authorized_writes],
                "grants": report.grants.as_dict(),
            },
        }
        if descriptor is not None:
            write_set_declaration = descriptor.get("write_set")
            if isinstance(write_set_declaration, dict):
                document["write_set"]["allowed_roots"] = list(write_set_declaration.get("allowed_roots") or [])
                document["write_set"]["protected_roots"] = list(write_set_declaration.get("protected_roots") or [])
        sys.stdout.write(canonical_json(document))
    else:
        print(f"write set: {report.state}")
        print(f"descriptor: {descriptor_state} ({descriptor_path})")
        if args.issue is None:
            print(
                "issue: (none) -- no write grant is consulted; pass --issue <N> to consume the "
                "grants recorded for the issue this run is about (chainlink #114)"
            )
        else:
            print(f"issue: {args.issue} -- only write grants recorded for this issue are honored")
        if descriptor is not None:
            write_set_declaration = descriptor.get("write_set")
            if isinstance(write_set_declaration, dict):
                allowed = [str(p) for p in (write_set_declaration.get("allowed_roots") or [])]
                protected = [str(p) for p in (write_set_declaration.get("protected_roots") or [])]
                print(f"allowed_roots: {', '.join(allowed) if allowed else '(none)'}")
                print(f"protected_roots: {', '.join(protected) if protected else '(none)'}")
        print(f"details: {report.details}")
        # Each class on its own line, labelled: an out-of-set file and a
        # write into a protected root are different breaches of the
        # installed skill's authority boundary 5 and a reader must not have
        # to tell them apart from the reason text (chainlink #103).
        for violation in report.violations:
            print(f"  violation [{violation.kind}]: {violation.path}: {violation.reason}")
        # chainlink #114: a protected write an active grant covered is
        # reported on its own line, naming the grant -- a clean verdict must
        # never read as "nothing was written into that protected root".
        for entry in report.authorized_writes:
            print(
                f"  authorized protected write [grant {entry.grant_id}]: {entry.path} "
                f"(issue {entry.issue}, op {entry.op}, issuer {entry.issuer} "
                f"[{entry.issuer_kind}], {entry.status}, expires {entry.expires_at})"
            )
        for entry in report.protected_surface:
            if entry.files == 0:
                print(f"  protected_root (matched no file): {entry.pattern}")
            else:
                print(
                    f"  protected_root: {entry.pattern} -- {entry.files} file(s), "
                    f"{entry.violations} violation(s), {entry.unattributed} unattributed, "
                    f"{entry.authorized} authorized by a write grant"
                )
        for rel in report.protected_unvouched:
            print(f"  protected (not vouched by any declaration, audit only): {rel}")
        if report.grants.entries or report.grants.rejected or report.grants.error:
            print(f"grant ledger: {report.grants.state} ({report.grants.ledger})")
            if report.grants.error:
                # The cause, not just the verdict: an unreadable trail is a
                # condition to fix, and `unreadable` alone names nothing.
                print(f"  ledger unreadable: {report.grants.error}")
            if report.grants.ledger_protected is not None:
                print(
                    f"  ledger inside declared protected root "
                    f"{report.grants.ledger_protected!r}, where ligature authorize-write refuses "
                    "to record a grant: no grant read from it was honored"
                )
            for entry in report.grants.entries:
                # The issuer's own note travels with the grant in the audit
                # view, so the text surface carries it too rather than making
                # the reader open the ledger to learn why it was issued.
                note = f" -- {entry['note']}" if entry["note"] else ""
                print(
                    f"  grant {entry['grant_id']}: {entry['status']} -- issue {entry['issue']}, "
                    f"{entry['op']} {entry['path']} ({entry['path_kind']}), issuer "
                    f"{entry['issuer']} [{entry['issuer_kind']}], ttl {entry['ttl_seconds']}s, "
                    f"expires {entry['expires_at']}{note}"
                )
            for rejected in report.grants.rejected:
                print(f"  grant line {rejected['line']}: rejected -- {rejected['reason']}")

    if report.state == "violations":
        return 1
    if report.state == "unknown":
        return 2
    return 0


_GATE_VERBS = {
    "r1-g16": cmd_gate_r1_g16,
    "g9": cmd_gate_g9,
    "g14": cmd_gate_g14,
    "g18": cmd_gate_g18,
    "g19": cmd_gate_g19,
    "g20": cmd_gate_g20,
}

_REPORT_VERBS = {
    "pilot-cluster": cmd_select_pilot_cluster,
    "gold-set-measurement": cmd_measure_gold_set,
    "feature-ledger": cmd_generate_feature_ledger,
    "contact-sheet": cmd_generate_contact_sheet,
}


def cmd_gate(args: argparse.Namespace) -> int:
    """`ligature gate <gate-id>` (docs/cli-contract.md §3): the nested
    stable spelling of the six standalone cross-artifact gates. Dispatches
    to the same handler the flat legacy alias uses -- one implementation,
    never a second that can drift from the first (docs/cli-contract.md §9)."""
    if getattr(args, "json", False):
        if args.gate_id == "g14":
            return cmd_gate_g14(args)
        if args.gate_id == "r1-g16":
            return cmd_gate_r1_g16(args)
        raise PipelineError("--json is currently supported only by `gate g14` and `gate r1-g16`")
    return _GATE_VERBS[args.gate_id](args)


def cmd_report(args: argparse.Namespace) -> int:
    """`ligature report <report-id>` (docs/cli-contract.md §6): the nested
    stable spelling of the four reporting commands, dispatching to the same
    handlers as their flat legacy aliases."""
    return _REPORT_VERBS[args.report_id](args)


def build_parser() -> argparse.ArgumentParser:
    """Construct the pipeline's argparse parser without running anything.

    Split out from `main()` (chainlink #55) so the actual registered CLI
    surface -- top-level flags, every subcommand, and each subcommand's own
    arguments -- can be introspected by tooling (the inventory drift test,
    future `#56`/`#58` nested-CLI wrappers) from the single place it is
    defined, instead of that tooling re-declaring its own copy of this list
    that could silently drift from what argparse actually dispatches."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Global options such as --workspace and --descriptor must precede the subcommand.\n"
            "Exit codes and JSON support are command-specific. Only commands whose usage lists "
            "--json accept it; run ligature contract [--json] for the bundled CLI contract."
        ),
    )
    parser.add_argument(
        "--workspace", type=Path, default=Path("."),
        help="workspace root (global option; place before the subcommand)",
    )
    parser.add_argument(
        "--descriptor",
        type=Path,
        default=None,
        help="Defaults to <workspace>/project-descriptor.json",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    validate_p = sub.add_parser(
        "validate",
        description=(
            "Boundary checks resolve concept references under each crate's declared "
            "specs_search_root in project-descriptor.json."
        ),
        help=(
            "Stage 4: G1a/G1b/G2+ over boundaries; resolves concept references under "
            "each crate's declared specs_search_root"
        ),
    )
    validate_p.set_defaults(func=cmd_validate)

    validate_interaction_p = sub.add_parser(
        "validate-interaction", help="Stage 4: G1a/G1b + computed eligibility over interaction (I) specs"
    )
    validate_interaction_p.set_defaults(func=cmd_validate_interaction)

    validate_exemption_p = sub.add_parser(
        "validate-exemption", help="Stage 4: G1a/G1b over boundary-required exemption objects"
    )
    validate_exemption_p.set_defaults(func=cmd_validate_exemption)

    validate_protocol_debt_p = sub.add_parser(
        "validate-protocol-debt", help="Stage 4: G1a/G1b over protocol-debt records"
    )
    validate_protocol_debt_p.set_defaults(func=cmd_validate_protocol_debt)

    validate_bridge_p = sub.add_parser(
        "validate-bridge", help="Stage 4: G1a/G1b/G2 over bridge specifications (chainlink #22)"
    )
    validate_bridge_p.set_defaults(func=cmd_validate_bridge)

    validate_evidence_p = sub.add_parser(
        "validate-evidence", help="Stage 4: G1a/G1b over evidence records (workspace-level)"
    )
    validate_evidence_p.set_defaults(func=cmd_validate_evidence)

    validate_conflict_resolution_p = sub.add_parser(
        "validate-conflict-resolution",
        help="Stage 4: G1a/G1b/G11 over evidence conflict-resolution records (workspace-level)",
    )
    validate_conflict_resolution_p.set_defaults(func=cmd_validate_conflict_resolution)

    validate_wp_p = sub.add_parser(
        "validate-work-package", help="Stage 7: schema + §10.1 checks over a work-package manifest"
    )
    validate_wp_p.add_argument("manifest", type=Path)
    validate_wp_p.add_argument(
        "--specs-search-root",
        type=Path,
        default=None,
        help="Root to resolve trusted_assumptions[].assumption_ref against (optional).",
    )
    validate_wp_p.set_defaults(func=cmd_validate_work_package)

    validate_promo_p = sub.add_parser(
        "validate-promotion", help="Stage 4.5: schema + §7.1 checks over a promotion receipt"
    )
    validate_promo_p.add_argument("receipt", type=Path)
    validate_promo_p.set_defaults(func=cmd_validate_promotion)

    accept_promo_p = sub.add_parser(
        "accept-promotion",
        help="Stage 4.5's own generator: deterministically compute and write a promotion receipt (chainlink #45)",
    )
    accept_promo_p.add_argument("cluster")
    accept_promo_p.add_argument("--reviewer", required=True)
    accept_promo_p.add_argument("--accepted-at", default=None)
    accept_promo_p.add_argument(
        "--policy-path", default=None,
        help=(
            "workspace-relative path to the accepted policy document (e.g. docs/reliance-policy.md) "
            "-- must itself be one of --artifact; its own 'Policy version: <name>@<major>.<minor>' "
            "line is read to compute policy_version. Defaults to the descriptor's "
            "compatibility_policy.reliance_policy_path; an explicit path that disagrees with "
            "that declaration is refused (chainlink #78)"
        ),
    )
    accept_promo_p.add_argument(
        "--artifact", action="append", default=[], required=True,
        help="workspace-relative path being accepted into this promotion, repeatable",
    )
    accept_promo_p.set_defaults(func=cmd_accept_promotion)

    record_ruling_p = sub.add_parser(
        "record-ruling",
        help=(
            "Record an explicit human verdict over an exact artifact set -- the human-ruling gate "
            "accept-promotion enforces before minting a receipt (chainlink #82)"
        ),
    )
    record_ruling_p.add_argument(
        "--reviewer", required=True,
        help="the named human making the ruling -- no default, no LLM-supplied value",
    )
    record_ruling_p.add_argument(
        "--verdict", required=True, choices=["ratified", "rejected"],
        help=(
            "`ratified`: this artifact may be relied on as it stands; `rejected`: it must not be "
            "(accept-promotion refuses either way for a rejected artifact, with the rejection named, "
            "and gate g14 refuses a rejected degradation record the same way)"
        ),
    )
    record_ruling_p.add_argument(
        "--artifact", action="append", default=[], required=True,
        help=(
            "workspace-relative path being ruled on, repeatable -- promotion artifacts AND closure "
            "records (specs/_closure/<cluster>.degradation.json, which gate g14 reads as chainlink "
            "#94/#97); anything in the workspace the manifest routine can hash"
        ),
    )
    record_ruling_p.add_argument(
        "--ruled-at", default=None,
        help="YYYY-MM-DD date of the ruling (defaults to today)",
    )
    record_ruling_p.add_argument(
        "--issuer-kind", choices=["human"], default="human",
        help=(
            "human (the only lane): a ruling over promotion/closure artifacts is the human gate "
            "accept-promotion and gate g14 enforce. Low-tier call-site decisions are recorded by "
            "`decide-callsites --issuer-kind verifier-agent` under policy instead (#292)"
        ),
    )
    record_ruling_p.set_defaults(func=cmd_record_ruling)

    accept_policy_p = sub.add_parser(
        "accept-policy",
        help="Record a reviewed change to the normative reliance-policy document (chainlink #78)",
    )
    accept_policy_p.add_argument("--reviewer", required=True)
    accept_policy_p.add_argument(
        "--policy-path", default=None,
        help=(
            "workspace-relative path of the policy document being accepted. Defaults to the "
            "descriptor's compatibility_policy.reliance_policy_path; an explicit path that "
            "disagrees with that declaration is refused"
        ),
    )
    accept_policy_p.add_argument(
        "--version", default=None,
        help=(
            "stamp the document's `Policy version:` marker line with this value "
            "(<name>@<major>[.<minor>], e.g. reliance-policy@1.2) before recording it. The "
            "marker line and nothing else in the document is rewritten; it is the way out of "
            "the placeholder `init` ships, and equally how a substantive policy change bumps "
            "its version. A human checkpoint like `approve`: never run it on a human's behalf"
        ),
    )
    accept_policy_p.set_defaults(func=cmd_accept_policy)

    sign_acceptance_policy_p = sub.add_parser(
        "sign-acceptance-policy",
        help=(
            "Human checkpoint: sign one stage acceptance policy with ssh-keygen and hash-pin "
            "its exact bytes (chainlink #283/#285). A policy edit without this fresh signature "
            "is refused"
        ),
    )
    sign_acceptance_policy_p.add_argument(
        "--reviewer", required=True,
        help="the named human signing the policy -- no default, no LLM-supplied value; a declared verifier-agent/supervisor identity is refused",
    )
    sign_acceptance_policy_p.add_argument(
        "--policy", default=None,
        help=f"workspace-relative policy path (default: {acceptance_policy.DEFAULT_POLICY_REL})",
    )
    sign_acceptance_policy_p.add_argument("--reviewed-at", default=None, help="YYYY-MM-DD date (defaults to today)")
    sign_acceptance_policy_p.add_argument(
        "--allowed-signers", required=True,
        help=(
            "allowed_signers file (ssh-keygen's format), resolved against the current directory. "
            "Its bytes must hash to project-descriptor.json write_set."
            + acceptance_policy.POLICY_SIGNERS_ANCHOR_FIELD
            + ", and are pinned in the signed ledger row"
        ),
    )
    sign_acceptance_policy_p.add_argument(
        "--signer", default=None,
        help=(
            "the allowed_signers principal/identity to verify (default: --reviewer); a declared "
            "verifier-agent/supervisor identity is refused. The namespace is fixed to ligature-policy"
        ),
    )
    signature_source = sign_acceptance_policy_p.add_mutually_exclusive_group(required=False)
    signature_source.add_argument(
        "--signing-key", default=None,
        help="private key to sign the canonical policy row with ssh-keygen -Y sign (unattended key; use --signature for an agent-held key)",
    )
    signature_source.add_argument(
        "--signature", default=None,
        help="a pre-made ssh-keygen -Y signature (armored) over the canonical policy row; pair with --print-signing-payload",
    )
    sign_acceptance_policy_p.add_argument(
        "--print-signing-payload", action="store_true",
        help=(
            "print the exact canonical policy-row bytes to stdout for an external `ssh-keygen -Y "
            "sign -n ligature-policy`, then exit without writing anything"
        ),
    )
    sign_acceptance_policy_p.set_defaults(func=cmd_sign_acceptance_policy)

    revoke_acceptance_policy_p = sub.add_parser(
        "revoke-acceptance-policy",
        help=(
            "Human checkpoint: revoke one signed stage acceptance policy with ssh-keygen; "
            "the policy then fails closed to human-required until re-signed (chainlink #291)"
        ),
    )
    revoke_acceptance_policy_p.add_argument(
        "--reviewer", required=True,
        help=(
            "the named human revoking the policy -- no default, no LLM-supplied value; a "
            "declared verifier-agent/supervisor identity is refused"
        ),
    )
    revoke_acceptance_policy_p.add_argument(
        "--reason", required=True,
        help="why the policy pin is withdrawn -- required audit context, never inferred",
    )
    revoke_acceptance_policy_p.add_argument(
        "--policy", default=None,
        help=f"workspace-relative policy path (default: {acceptance_policy.DEFAULT_POLICY_REL})",
    )
    revoke_acceptance_policy_p.add_argument(
        "--revoked-at", default=None, help="YYYY-MM-DD date (defaults to today)"
    )
    revoke_acceptance_policy_p.add_argument(
        "--allowed-signers", required=True,
        help=(
            "allowed_signers file (ssh-keygen's format), resolved against the current directory. "
            "Its bytes must hash to project-descriptor.json write_set."
            + acceptance_policy.POLICY_SIGNERS_ANCHOR_FIELD
        ),
    )
    revoke_acceptance_policy_p.add_argument(
        "--signer", default=None,
        help=(
            "the allowed_signers principal/identity to verify (default: --reviewer); a declared "
            "verifier-agent/supervisor identity is refused"
        ),
    )
    revoke_signature_source = revoke_acceptance_policy_p.add_mutually_exclusive_group(required=False)
    revoke_signature_source.add_argument(
        "--signing-key", default=None,
        help="private key to sign the canonical revocation row with ssh-keygen -Y sign",
    )
    revoke_signature_source.add_argument(
        "--signature", default=None,
        help="a pre-made armored ssh-keygen -Y signature over the canonical revocation row",
    )
    revoke_acceptance_policy_p.add_argument(
        "--print-signing-payload", action="store_true",
        help=(
            "print the exact canonical revocation-row bytes to stdout for an external "
            "`ssh-keygen -Y sign -n ligature-policy`, then exit without writing anything"
        ),
    )
    revoke_acceptance_policy_p.set_defaults(func=cmd_revoke_acceptance_policy)

    spot_check_p = sub.add_parser(
        "spot-check-approval",
        help=(
            "Human checkpoint: record confirm/reject over a deterministically sampled "
            "verifier-agent approval (chainlink #291)"
        ),
    )
    spot_check_p.add_argument(
        "--verification-id", required=True, metavar="VR-ID",
        help="the verification record id whose approval was sampled",
    )
    spot_check_p.add_argument(
        "--batch-id", required=True, metavar="BATCH",
        help=(
            "the commit-reveal sampling batch that selected this verification; the decision is "
            "signed against its commitment (chainlink #293)"
        ),
    )
    spot_check_p.add_argument(
        "--decision", required=True, choices=["confirm", "reject"],
        help=(
            "`confirm` lets a re-run of approve-stage proceed; `reject` is terminal and lists the "
            "policy's approvals/grants for re-review"
        ),
    )
    spot_check_p.add_argument(
        "--reviewer", required=True,
        help=(
            "the named human making the decision -- no default, no LLM-supplied value; a declared "
            "verifier-agent/supervisor identity is refused"
        ),
    )
    spot_check_p.add_argument("--reviewed-at", default=None, help="YYYY-MM-DD date (defaults to today)")
    spot_check_p.add_argument(
        "--allowed-signers", required=True,
        help=(
            "allowed_signers file (ssh-keygen's format), resolved against the current directory; "
            "its bytes must hash to project-descriptor.json write_set."
            + acceptance_policy.POLICY_SIGNERS_ANCHOR_FIELD
        ),
    )
    spot_check_p.add_argument(
        "--signer", default=None,
        help="the allowed_signers principal to verify (default: --reviewer); automation identities are refused",
    )
    spot_check_source = spot_check_p.add_mutually_exclusive_group(required=False)
    spot_check_source.add_argument(
        "--signing-key", default=None,
        help="private key to sign the canonical decision with ssh-keygen -Y sign",
    )
    spot_check_source.add_argument(
        "--signature", default=None,
        help="a pre-made armored ssh-keygen -Y signature over the canonical decision",
    )
    spot_check_p.add_argument(
        "--print-signing-payload", action="store_true",
        help=(
            "print the exact canonical decision bytes for an external `ssh-keygen -Y sign -n "
            f"{acceptance_policy.SPOT_CHECK_SIGNATURE_NAMESPACE}`, then exit without writing"
        ),
    )
    spot_check_p.add_argument("--json", action="store_true", help="emit the audit row as JSON")
    spot_check_p.set_defaults(func=cmd_spot_check_approval)

    spot_check_batch_p = sub.add_parser(
        "spot-check-batch",
        help=(
            "Human checkpoint: open, seal or close a commit-reveal sampling batch for verifier-"
            "agent approvals and call-site decisions (chainlink #293)"
        ),
    )
    spot_check_batch_p.add_argument(
        "--stage", required=True, choices=["open", "seal", "close"],
        help=(
            "open publishes the signed secret commitment; seal signs the frozen candidate "
            "manifest; close reveals the secret and prints the selected candidates"
        ),
    )
    spot_check_batch_p.add_argument("--batch-id", required=True, metavar="BATCH", help="the batch token")
    spot_check_batch_p.add_argument(
        "--secret-file", default=None,
        help="a file containing the 256-bit batch secret as 64 hex characters (open and close)",
    )
    spot_check_batch_p.add_argument(
        "--candidates", default=None,
        help=(
            "a JSON array of verification ids (or {\"verification_ids\": [...]}) to seal; every id "
            "must name a passing record under the batch's policy acceptance (seal)"
        ),
    )
    spot_check_batch_p.add_argument(
        "--policy", default=None,
        help="workspace-relative signed acceptance policy (default: docs/acceptance-policy.json)",
    )
    spot_check_batch_p.add_argument(
        "--reviewer", required=True,
        help="the named human performing the batch act; a declared automation identity is refused",
    )
    spot_check_batch_p.add_argument("--reviewed-at", default=None, help="YYYY-MM-DD date (defaults to today)")
    spot_check_batch_p.add_argument(
        "--allowed-signers", required=True,
        help=(
            "allowed_signers file (ssh-keygen's format), resolved against the current directory; "
            "its bytes must hash to project-descriptor.json write_set."
            + acceptance_policy.POLICY_SIGNERS_ANCHOR_FIELD
        ),
    )
    spot_check_batch_p.add_argument(
        "--signer", default=None,
        help="the allowed_signers principal to verify (default: --reviewer); automation identities are refused",
    )
    spot_check_batch_source = spot_check_batch_p.add_mutually_exclusive_group(required=False)
    spot_check_batch_source.add_argument(
        "--signing-key", default=None,
        help="private key to sign the batch event with ssh-keygen -Y sign",
    )
    spot_check_batch_source.add_argument(
        "--signature", default=None,
        help="a pre-made armored ssh-keygen -Y signature over the batch event",
    )
    spot_check_batch_p.add_argument("--json", action="store_true", help="emit the event as JSON")
    spot_check_batch_p.set_defaults(func=cmd_spot_check_batch)

    acceptance_audit_p = sub.add_parser(
        "acceptance-audit",
        help=(
            "Read-only report of every verifier-agent approval and grant with spot-check and "
            "revocation status (chainlink #291)"
        ),
    )
    acceptance_audit_p.add_argument(
        "--policy", default=None,
        help=(
            "workspace-relative signed acceptance policy used to report whether a current "
            "approval falls in the spot-check sample"
        ),
    )
    acceptance_audit_p.add_argument("--json", action="store_true", help="emit the report as JSON")
    acceptance_audit_p.set_defaults(func=cmd_acceptance_audit)

    register_agent_p = sub.add_parser(
        "register-agent",
        help=(
            "Declare an agent's author/verifier role before it acts; appends a self-hashed row "
            "to ci/results/agent_registrations.jsonl (chainlink #306)"
        ),
    )
    register_agent_p.add_argument(
        "--role", required=True, choices=list(acceptance_policy.AGENT_ROLES),
        help="the declared role: author or verifier",
    )
    register_agent_p.add_argument("--identity", required=True, help="agent identity being registered")
    register_agent_p.add_argument("--run", required=True, help="the agent run id being registered")
    register_agent_p.add_argument("--model", default=None, help="optional model identifier for audit")
    register_agent_p.add_argument(
        "--policy", default=None,
        help=(
            "workspace-relative signed acceptance policy path whose reviewer identity "
            f"is also refused (default: {acceptance_policy.DEFAULT_POLICY_REL})"
        ),
    )
    register_agent_p.set_defaults(func=cmd_register_agent)

    verify_stage_p = sub.add_parser(
        "verify-stage",
        help=(
            "Run the deterministic acceptance checks over a stage (or named artifacts) and write "
            "replayable verification records; no approval authority (chainlink #283)"
        ),
    )
    verify_stage_p.add_argument("stage", help="stage label, e.g. stage-3 or stage-8a")
    verify_stage_p.add_argument(
        "--artifact", action="append", default=[],
        help="target path to verify (repeatable); with none, every *.draft under --stage-dir is discovered",
    )
    verify_stage_p.add_argument("--stage-dir", default=None, help="directory to discover staged drafts under")
    verify_stage_p.add_argument(
        "--decisions", default=None,
        help=(
            "proposed Stage 8A decisions file to verify as one batch; valid only with stage-8a, "
            "requires a signed policy that allows low-tier call-site decisions, and stores the "
            "resolved batch manifest in the verification record (chainlink #296)"
        ),
    )
    verify_stage_p.add_argument(
        "--risk-tier", default=None, choices=list(acceptance_policy.RISK_TIERS),
        help=(
            "optional assertion of the risk tier; the signed policy derives it from "
            "artifact_risk_tiers/default_risk_tier, and this may only restate or raise it "
            "(chainlink #284)"
        ),
    )
    verify_stage_p.add_argument("--policy", default=None, help="workspace-relative signed acceptance policy path")
    verify_stage_p.add_argument("--author", required=True, help="authoring identity (must differ from --verifier)")
    verify_stage_p.add_argument("--author-run", required=True, help="authoring run id (must differ from --verifier-run)")
    verify_stage_p.add_argument("--author-model", default=None)
    verify_stage_p.add_argument("--verifier", required=True, help="verifier-agent identity")
    verify_stage_p.add_argument("--verifier-run", required=True, help="verifier run id")
    verify_stage_p.add_argument("--verifier-model", default=None)
    verify_stage_p.add_argument("--source-commit", default=None, help="source commit to pin (defaults to workspace HEAD)")
    verify_stage_p.add_argument(
        "--report", action="append", default=[],
        help="workspace-relative report/evidence file to hash into the record (repeatable)",
    )
    verify_stage_p.add_argument(
        "--gate", action="append", default=[],
        help="gate id to run (repeatable: g18, g20, g9, r1-g16); default is stage-shaped",
    )
    verify_stage_p.add_argument("--json", action="store_true", help="emit the verification records as JSON")
    verify_stage_p.set_defaults(func=cmd_verify_stage)

    check_stage_p = sub.add_parser(
        "check-stage",
        help=(
            "Read-only stage orchestration check: replay signed stage-manifest evidence and "
            "report per artifact ready/blocked/pending-human/complete with reason codes "
            "(chainlink #294)"
        ),
    )
    check_stage_p.add_argument("--stage", required=True, help="stage id declared in the signed stage manifest")
    check_stage_p.add_argument(
        "--artifact", action="append", default=[],
        help="optional explicit artifact path to report (repeatable); by default the manifest permitted paths and staged drafts are discovered",
    )
    check_stage_p.add_argument("--policy", default=None, help="workspace-relative signed acceptance policy path")
    check_stage_p.add_argument("--json", action="store_true", help="emit the stage check report as JSON")
    check_stage_p.set_defaults(func=cmd_check_stage)

    approve_stage_p = sub.add_parser(
        "approve-stage",
        help=(
            "Policy engine: approve verifier-agent-eligible artifacts with a passing verification "
            "record and a one-shot grant; emit pending-human steps for the rest (chainlink #283)"
        ),
    )
    approve_stage_p.add_argument("stage", help="stage label, e.g. stage-3 or stage-8a")
    approve_stage_p.add_argument("--issue", type=int, required=True, metavar="N", help="issue the one-shot grant is scoped to")
    approve_stage_p.add_argument(
        "--artifact", action="append", default=[],
        help="target path to approve (repeatable); with none, every *.draft under --stage-dir is discovered",
    )
    approve_stage_p.add_argument("--stage-dir", default=None)
    approve_stage_p.add_argument(
        "--risk-tier", default=None, choices=list(acceptance_policy.RISK_TIERS),
        help=(
            "optional assertion of the risk tier; the signed policy derives it, and this may "
            "only restate or raise it (chainlink #284)"
        ),
    )
    approve_stage_p.add_argument("--policy", default=None, help="workspace-relative signed acceptance policy path")
    approve_stage_p.add_argument("--approver", required=True, help="verifier-agent identity performing the approval")
    approve_stage_p.add_argument("--approver-run", required=True, help="verifier run id that produced the verification")
    approve_stage_p.add_argument("--reviewed-at", default=None, help="YYYY-MM-DD approval date (defaults to today)")
    approve_stage_p.add_argument("--json", action="store_true", help="emit per-artifact results as JSON")
    approve_stage_p.set_defaults(func=cmd_approve_stage)

    reduce_scope_p = sub.add_parser(
        "reduce-scope",
        help=(
            "Human checkpoint: record an unverifiable region (functions/obligations a pinned "
            "verifier cannot handle) in ci/results/scope_reductions.jsonl (chainlink #232/#238)"
        ),
    )
    reduce_scope_p.add_argument("--cluster", required=True, help="cluster whose verified scope is narrowed")
    reduce_scope_p.add_argument(
        "--work-package", required=True, metavar="WP-ID",
        help="canonical ci/manifest/<work_package>.json that must declare every named region member",
    )
    reduce_scope_p.add_argument(
        "--function", action="append", default=[], metavar="RUST_PATH",
        help=(
            "qualified Rust path (e.g. scheduler::TaskQueue::pop_ready) to move out of verified "
            "scope; repeatable. At least one --function or --obligation is required"
        ),
    )
    reduce_scope_p.add_argument(
        "--obligation", action="append", default=[], metavar="ID",
        help="obligation or bridge id to move out of verified scope; repeatable",
    )
    reduce_scope_p.add_argument("--reason", required=True, help="the reviewed reason for the reduction")
    reduce_scope_p.add_argument(
        "--capability-gap", required=True,
        help="the specific verifier capability gap, e.g. CG3 or kani-ssse3-intrinsic-lowering",
    )
    reduce_scope_p.add_argument(
        "--evidence", required=True,
        help="workspace-relative evidence path for the gap (attempt log, report); hashed and pinned",
    )
    reduce_scope_p.add_argument(
        "--verifier", required=True, choices=list(scope_reduction.VERIFIERS),
        help="the pinned verifier whose scope is reduced",
    )
    reduce_scope_p.add_argument("--tool-version", required=True, help="the exact pinned verifier/tool version")
    reduce_scope_p.add_argument(
        "--reviewer", required=True,
        help="the named human making the decision -- no default, no LLM-supplied value",
    )
    reduce_scope_p.set_defaults(func=cmd_reduce_scope)

    restore_scope_p = sub.add_parser(
        "restore-scope",
        help=(
            "Human checkpoint: widen a reduced region back, only under a strictly newer tool pin "
            "(chainlink #232/#238)"
        ),
    )
    restore_scope_p.add_argument(
        "--reduction-id", required=True, metavar="SR-ID",
        help="the active reduce entry to restore; unknown, restore-entry and already-restored ids are refused",
    )
    restore_scope_p.add_argument(
        "--evidence", required=True,
        help="workspace-relative evidence of the widened capability; hashed and pinned",
    )
    restore_scope_p.add_argument(
        "--tool-version", required=True,
        help="the exact pinned verifier/tool version; must be strictly newer than the reduction's",
    )
    restore_scope_p.add_argument(
        "--reviewer", required=True,
        help="the named human making the decision -- no default, no LLM-supplied value",
    )
    restore_scope_p.set_defaults(func=cmd_restore_scope)

    accept_fixture_p = sub.add_parser(
        "accept-fixture-value",
        help="Record explicit acceptance of an unchanged legitimate descriptor example value (#145)",
    )
    accept_fixture_p.add_argument(
        "--path", required=True,
        help="descriptor field path, such as port_source.oracle_build_command",
    )
    accept_fixture_p.add_argument("--reviewer", required=True, help="human identity making the decision")
    accept_fixture_p.add_argument(
        "--accepted-at", default=None, metavar="YYYY-MM-DD",
        help="review date (defaults to today); binds the acceptance record to a human decision",
    )
    accept_fixture_p.set_defaults(func=cmd_accept_fixture_value)

    draft_p = sub.add_parser(
        "draft",
        help="Stage 0/3: one-shot LLM draft (destination checked against the write set before generation)",
        epilog=draft_template_registry_help(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    draft_p.add_argument("stage", choices=list(draft_template_stages))
    draft_p.add_argument(
        "template_name",
        metavar="template",
        help=(
            "which template to draft with -- every shipped template is listed below and by "
            "`draft --help`; an unknown name is refused with that list, not a bare 'no template at ...'"
        ),
    )
    draft_p.add_argument("target", type=Path, help="Target artifact path the draft will eventually promote to")
    draft_p.add_argument(
        "--var", action="append", default=[],
        help=(
            "key=value, repeatable; closure-profile-drafting requires "
            "work_packages=<JSON array of approved plan or generated manifest WP ids>"
        ),
    )
    draft_p.set_defaults(func=cmd_draft)

    approve_p = sub.add_parser("approve", help="Review checkpoint: promote a draft")
    approve_p.add_argument("target", type=Path)
    approve_p.add_argument("--reviewer", required=True)
    approve_p.add_argument("--reviewed-at", default=None)
    approve_p.set_defaults(func=cmd_approve)

    approve_pair_p = sub.add_parser(
        "approve-pair",
        help="Review and atomically promote a new non-pairwise interaction plus its protocol-debt record",
    )
    approve_pair_p.add_argument("interaction_target", type=Path)
    approve_pair_p.add_argument("protocol_debt_target", type=Path)
    approve_pair_p.add_argument("--reviewer", required=True)
    approve_pair_p.add_argument("--reviewed-at", default=None)
    approve_pair_p.set_defaults(func=cmd_approve_pair)

    approve_exemption_pair_p = sub.add_parser(
        "approve-exemption-pair",
        help=(
            "Review and atomically promote a new interaction plus a reviewed exemption covering it "
            "(R2's exemption bootstrap, chainlink #46)"
        ),
    )
    approve_exemption_pair_p.add_argument("interaction_target", type=Path)
    approve_exemption_pair_p.add_argument("exemption_target", type=Path)
    approve_exemption_pair_p.add_argument("--reviewer", required=True)
    approve_exemption_pair_p.add_argument("--reviewed-at", default=None)
    approve_exemption_pair_p.set_defaults(func=cmd_approve_exemption_pair)

    promote_evidence_p = sub.add_parser(
        "promote-evidence",
        help=(
            "Mechanically promote a staged evidence draft to its target (evidence/*.json) and "
            "record the move -- the Stage 0 promotion path approve() cannot provide (chainlink #79)"
        ),
    )
    promote_evidence_p.add_argument("target", type=Path)
    promote_evidence_p.set_defaults(func=cmd_promote_evidence)

    record_assurance_p = sub.add_parser(
        "record-assurance",
        help=(
            "Assemble a work package's assurance report from verifier proof certificates and "
            "write it to the manifest's report.emit path -- the achieved side gate-g14 reads "
            "(chainlink #87)"
        ),
    )
    record_assurance_p.add_argument(
        "work_package",
        help=(
            "work-package id (e.g. WP-DATE-CREUSOT) or the manifest itself, "
            "ci/manifest/<id>.json -- the file gate-g14 reads"
        ),
    )
    record_assurance_p.add_argument(
        "--proof",
        action="append",
        default=[],
        metavar="OBLIGATION=PATH",
        help=(
            "which proof certificate discharges which obligation -- repeatable, once per "
            "obligation; PATH is workspace-relative and is a directory holding why3find's "
            "proof.json, that certificate itself, or a native Creusot 0.16 "
            "why3find.proofs/*.json certificate (e.g. "
            "--proof Weekday.C1=rust/date-creusot-core/verif/date_creusot_core_rlib/weekday/"
            "weekday_from_days, or --proof Month.C001=rust/date-creusot-core/why3find.proofs/"
            "verif.date_creusot_core_rlib.month.impl_Month.ok.json)"
        ),
    )
    record_assurance_p.add_argument(
        "--verus-json",
        metavar="PATH",
        help=(
            "official Verus --output-json result file (workspace-relative); required with "
            "--verus-function for Verus guarantees"
        ),
    )
    record_assurance_p.add_argument(
        "--verus-function",
        action="append",
        default=[],
        metavar="OBLIGATION=FUNCTION",
        help=(
            "bind a guarantee whose manifest harness is 'verus' to the exact func-details key; "
            "repeatable, and the function "
            "must put #![verifier::proof_note(\"ligature:<obligation>\")] inside its ensures clause"
        ),
    )
    record_assurance_p.add_argument(
        "--verus-input-domain",
        action="append",
        default=[],
        metavar="OBLIGATION=DOMAIN",
        help=(
            "declare the input domain a Verus proof actually assumes, one repeatable mapping "
            "per obligation already bound by --verus-function. Verus's official --output-json "
            "exposes no `requires` clause, so this reviewed declaration is the only honest "
            "source for evidence.scope.input_domain. The declared text is recorded verbatim, "
            "labelled `declared` (a human claim, never machine-verified), and compared exactly "
            "with the manifest's minimum_scope.input_domain; a missing or mismatching "
            "declaration is refused, never guessed or copied from the requirement. It is also "
            "refused when the manifest declares no minimum_scope.input_domain to answer. "
            "Requires --verus-input-domain-declared-by"
        ),
    )
    record_assurance_p.add_argument(
        "--verus-input-domain-declared-by",
        metavar="IDENTITY",
        help=(
            "the human who declares every --verus-input-domain value (for example a reviewer "
            "name or `Name <email>`), recorded as evidence.scope.input_domain_declared_by "
            "beside a SHA-256 of the declared text. No default: provenance is never inferred "
            "or attributed to the tool"
        ),
    )
    record_assurance_p.add_argument(
        "--kani-crate",
        metavar="PATH",
        help=(
            "Cargo package directory containing Cargo.toml (workspace-relative); required with "
            "--kani-harness. Cargo metadata must pass --locked; Ligature reruns this package "
            "during recording and G14"
        ),
    )
    record_assurance_p.add_argument(
        "--kani-harness",
        action="append",
        default=[],
        metavar="OBLIGATION=HARNESS",
        help=(
            "bind one obligation to its bare manifest-declared kani_... Rust function; repeatable. "
            "Only the pinned cargo-kani 0.68.0 is supported; the supported intake uses regular output, not --export-json. Ligature resolves "
            "the name with --only-codegen and manifest features using Kani's "
            "`*.kani-metadata.json` `proof_harnesses[].pretty_name`. Exactly one fully qualified "
            "identity must match; missing and ambiguous "
            "names fail. Ligature reruns that identity with --exact and accepts only fresh "
            "`result_output_dir/<qualified-harness>` output with complete checks and zero failed "
            "checks. Explicit harness assertions must be SUCCESS; ancillary UNREACHABLE safety "
            "checks are retained in the report summary, while unreachable assertions and cover "
            "properties are not accepted as proof. The complete aggregate and "
            "VERIFICATION:- SUCCESSFUL summaries are required. G14 repeats the run and matches "
            "the recorded summary; a legacy record without one is refused if the rerun has "
            "unreachable checks. Recording and G14 can take minutes and several GB per harness; "
            "Ligature prints per-harness progress to stderr. "
            "Bounded scope cannot satisfy a broader manifest minimum_scope"
        ),
    )
    record_assurance_p.add_argument(
        "--external-result",
        action="append",
        default=[],
        metavar="OBLIGATION=PATH",
        help=(
            "bind one obligation whose manifest harness is a descriptor-declared "
            "external-<name> evidence kind to its versioned result document (workspace-relative); "
            "repeatable. record-assurance checks the result's format, obligation, evidence kind, "
            "pinned tool name/version/hash, claim vocabulary, closure ceiling and exact Rust "
            "source snapshot before writing a record, and G14 re-reads the same result. External "
            "evidence is statistical/observational: it can never satisfy postcondition-holds, and "
            "a closure containing it must declare closure_kind 'partial', not deductive/bounded"
        ),
    )
    record_assurance_p.add_argument(
        "--bridges-only",
        action="store_true",
        help=(
            "write a bridge-only report for a manifest with no provided guarantees and at least "
            "one required bridge; requires a project descriptor and a clean G9 validation, then "
            "copies only the manifest's current passing G9 records"
        ),
    )
    record_assurance_p.set_defaults(func=cmd_record_assurance)

    extract_c_static_p = sub.add_parser(
        "extract-c-static",
        help="Stage 8A: extract C_static call sites per crate into ci/results/c_static (chainlink #24)",
    )
    extract_c_static_p.add_argument(
        "--target", required=True,
        help="Rust target triple this observation is relative to -- required, never guessed",
    )
    extract_c_static_p.add_argument("--feature", action="append", default=[])
    extract_c_static_p.add_argument("--cfg", action="append", default=[])
    extract_c_static_p.set_defaults(func=cmd_extract_c_static)

    extract_scope_p = sub.add_parser(
        "extract-scope",
        help=(
            "Stage 8A: compute one cluster's reviewed scope/reachability result from its "
            "closure profile (plan.md §8.6, chainlink #218)"
        ),
    )
    extract_scope_p.add_argument(
        "--cluster", required=True,
        help="closure profile cluster whose promoted `scope` declaration is computed",
    )
    extract_scope_p.add_argument(
        "--compiler-evidence", type=Path, default=None,
        help=(
            "compiler-backed analysis JSON used to establish `outside`; it is only trusted when "
            "the profile's reviewed `scope.compiler_analysis` producer is executed and reproduces "
            "it, otherwise the walk reports reachable/indeterminate"
        ),
    )
    extract_scope_p.add_argument(
        "--check", action="store_true",
        help=(
            "re-open the existing result and fail closed on a stale declaration, source, build or "
            "evidence binding, or on any classification/site/count that differs from a fresh "
            "recomputation; writes nothing"
        ),
    )
    extract_scope_p.add_argument(
        "--out", type=Path, default=None,
        help="write/read the result here instead of ci/results/scope/<cluster>.json",
    )
    extract_scope_p.set_defaults(func=cmd_extract_scope)

    run_verifier_p = sub.add_parser(
        "run-verifier",
        help=(
            "Resolve one work package's selected verifier run and execute it in isolated "
            "build/proof/config roots with pinned inputs and an atomic run record "
            "(plan.md §8.6, chainlink #219)"
        ),
    )
    run_verifier_p.add_argument(
        "--work-package", default=None,
        help=(
            "work-package manifest id (ci/manifest/<id>.json) whose verifier run to resolve; "
            "required unless --check is used"
        ),
    )
    run_verifier_p.add_argument(
        "--verifier", choices=verifier_run.VERIFIERS, default=None,
        help=(
            "verifier to run; inferred only when the manifest's provided guarantee harnesses "
            "name exactly one verifier"
        ),
    )
    run_verifier_p.add_argument(
        "--run-id", default=None,
        help="stable run id; defaults to a UTC timestamp plus a short random suffix",
    )
    run_verifier_p.add_argument(
        "--output-root", type=Path, default=None,
        help="root for per-run evidence (default: ci/results/verifier-runs)",
    )
    run_verifier_p.add_argument(
        "--cargo", default="cargo",
        help="Cargo executable to invoke (default: cargo)",
    )
    run_verifier_p.add_argument(
        "--extra-arg", action="append", default=[],
        help="extra argument appended to the verifier invocation; repeatable",
    )
    run_verifier_p.add_argument(
        "--timeout", type=int, default=3600,
        help="verifier command timeout in seconds (default: 3600)",
    )
    run_verifier_p.add_argument(
        "--fetch-cache", action="store_true",
        help=(
            "explicitly run cargo fetch --locked into ci/cache/cargo-home/<lockfile-sha256>/ "
            "and exit; default runs never fetch"
        ),
    )
    run_verifier_p.add_argument(
        "--dry-run", action="store_true",
        help="resolve and print the run configuration without creating or executing anything",
    )
    run_verifier_p.add_argument(
        "--check", type=Path, default=None,
        help=(
            "revalidate a published run.json (or its directory) against the current inputs, "
            "configuration digest and output hashes; executes nothing"
        ),
    )
    run_verifier_p.add_argument(
        "--json", action="store_true", help="machine-readable output",
    )
    run_verifier_p.set_defaults(func=cmd_run_verifier)

    export_verifier_run_p = sub.add_parser(
        "export-verifier-run",
        help=(
            "Export one published verifier run as a read-only version record "
            "scoped to this workspace (chainlink #256)"
        ),
    )
    export_verifier_run_p.add_argument(
        "--run", type=Path, required=True,
        help="a published run.json or its run directory",
    )
    export_verifier_run_p.add_argument(
        "--out", type=Path, default=None,
        help="unsupported; export JSON to stdout and redirect it yourself if needed",
    )
    export_verifier_run_p.set_defaults(func=cmd_export_verifier_run)

    check_verifier_run_p = sub.add_parser(
        "check-verifier-run",
        help=(
            "Recompute a verifier run's recorded evidence and compare it with "
            "a retained export; executes no verifier (chainlink #256)"
        ),
    )
    check_verifier_run_p.add_argument(
        "--run", type=Path, required=True,
        help="a published run.json or its run directory",
    )
    check_verifier_run_p.add_argument(
        "--expected", type=Path, default=None,
        help=(
            "a previously retained export; without it the raw run.json digest "
            "is only a baseline for a later comparison"
        ),
    )
    check_verifier_run_p.add_argument(
        "--json", action="store_true", help="machine-readable evidence report",
    )
    check_verifier_run_p.set_defaults(func=cmd_check_verifier_run)

    validate_callsites_p = sub.add_parser(
        "validate-callsites",
        help="Stage 8A: G1a/G1b over C_static reports, incl. recomputed coverage (workspace-level)",
    )
    validate_callsites_p.set_defaults(func=cmd_validate_callsites)

    decide_callsites_p = sub.add_parser(
        "decide-callsites",
        help=(
            "Stage 8A: record human risk-tier decisions for C_static call sites, in the "
            "reports and the decision ledger (chainlink #211)"
        ),
    )
    decide_callsites_p.add_argument(
        "--decisions", required=True, type=Path,
        help=(
            "JSON decisions file: {\"decisions\": [{\"callsite_id\": ..., "
            "\"risk_tier\": \"low|medium|high|critical\", \"rationale\": ..., "
            "\"report_id\": optional}]} -- every id must exist in a currently valid report"
        ),
    )
    decide_callsites_p.add_argument(
        "--reviewer", required=True,
        help="the named human making the decisions -- no default, no LLM-supplied value",
    )
    decide_callsites_p.add_argument(
        "--issuer-kind", choices=list(callsite_decisions.ISSUER_KINDS),
        default=callsite_decisions.ISSUER_KIND_HUMAN,
        help=(
            "human (default) or, under a signed policy that allows low-tier call-site "
            "decisions, verifier-agent with --verification-id/--policy. Medium/high/critical "
            "decisions stay human-required (chainlink #292)"
        ),
    )
    decide_callsites_p.add_argument(
        "--verification-id", default=None,
        help=(
            "passing verification record id that authorizes a verifier-agent low-tier decision; "
            "required with --issuer-kind verifier-agent"
        ),
    )
    decide_callsites_p.add_argument(
        "--policy", default=None,
        help=(
            "workspace-relative signed acceptance policy governing a verifier-agent decision; "
            "the default policy path is used when omitted"
        ),
    )
    decide_callsites_p.add_argument(
        "--decided-at", default=None,
        help="YYYY-MM-DD date of the decision set (defaults to today); recorded as reviewed_at",
    )
    decide_callsites_p.set_defaults(func=cmd_decide_callsites)

    gate_r1_g16_p = sub.add_parser(
        "gate-r1-g16",
        help="Stage 8A: reconcile C_static against I (R1) and apply G16; --json separates acceptance and completeness",
    )
    gate_r1_g16_p.add_argument("--json", action="store_true", help="emit the versioned R1/G16 reconciliation report")
    gate_r1_g16_p.set_defaults(func=cmd_gate_r1_g16)

    render_witness_p = sub.add_parser(
        "render-witness",
        help="Dispatch a witness's canonical result through the renderer contract (chainlink #28)",
    )
    render_witness_p.add_argument("witness_id", help="e.g. W-TQ-LOAD-FACTOR")
    render_witness_p.add_argument("--renderer", required=True, help="the DECLARED renderer to dispatch to")
    render_witness_p.set_defaults(func=cmd_render_witness)

    validate_witness_p = sub.add_parser(
        "validate-witness",
        description=(
            "Witness query references resolve under each crate's declared "
            "specs_search_root in project-descriptor.json."
        ),
        help=(
            "G1a/G1b/G2 over witness specs and canonical results; query references resolve "
            "under each crate's declared specs_search_root (chainlink #27/#149)"
        ),
    )
    validate_witness_p.set_defaults(func=cmd_validate_witness)

    validate_gold_set_p = sub.add_parser(
        "validate-gold-set",
        help="G1a/G1b over human gold sets (chainlink #26)",
    )
    validate_gold_set_p.set_defaults(func=cmd_validate_gold_set)

    measure_gold_set_p = sub.add_parser(
        "measure-gold-set",
        help="Measure I against a human gold set: precision, recall, omission (chainlink #26)",
    )
    measure_gold_set_p.add_argument("--no-write", action="store_true")
    measure_gold_set_p.set_defaults(func=cmd_measure_gold_set)

    check_bridges_p = sub.add_parser(
        "check-bridges",
        help="Stage 8A: compile bridge_logic and dispatch each harness to its verifier; runtime depends on configured backends (#47)",
        description="Generate and check bridge harnesses in the selected workspace. Prints per-harness progress; verifier cost depends on the configured backend.",
        epilog="Global options must precede this command, for example: ligature --workspace <dir> check-bridges",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    check_bridges_p.set_defaults(func=cmd_check_bridges)

    gate_g9_p = sub.add_parser(
        "gate-g9",
        help="Stage 8A: G9 -- the recorded bridge check must be about the bridge it names (#47)",
    )
    gate_g9_p.set_defaults(func=cmd_gate_g9)

    validate_closure_p = sub.add_parser(
        "validate-closure",
        help="Stage 8C: G1a/G1b + G17 over closure profiles and degradation records (chainlink #25)",
    )
    validate_closure_p.set_defaults(func=cmd_validate_closure)

    gate_g14_p = sub.add_parser(
        "gate-g14",
        help="Stage 8C: G14 transitive closure + CG6 discharge, per cluster; reruns Kani evidence and can take minutes and several GB per harness (chainlink #25)",
    )
    gate_g14_p.add_argument("--json", action="store_true", help="emit the versioned G14 scope/evidence report")
    gate_g14_p.set_defaults(func=cmd_gate_g14)

    select_pilot_cluster_p = sub.add_parser(
        "select-pilot-cluster",
        help="plan.md §14: mechanized, verifier-agnostic first-pilot-cluster ranking (chainlink #4)",
    )
    select_pilot_cluster_p.set_defaults(func=cmd_select_pilot_cluster)

    gate_g18_p = sub.add_parser(
        "gate-g18",
        help="Stage 4: G18 -- every witness_required query has a witness spec and rendering (#29)",
    )
    gate_g18_p.set_defaults(func=cmd_gate_g18)

    gate_g19_p = sub.add_parser(
        "gate-g19",
        help="Stage 8A/CI: G19 -- regenerate and compare a witness's value_hash, never render_hash (#30)",
    )
    gate_g19_p.set_defaults(func=cmd_gate_g19)

    gate_g20_p = sub.add_parser(
        "gate-g20",
        help="Stage 4.5: G20 -- must-vary vs constant, fixture-family consistency, warn (#31)",
    )
    gate_g20_p.set_defaults(func=cmd_gate_g20)

    generate_feature_ledger_p = sub.add_parser(
        "generate-feature-ledger",
        help="Stage 4.5: generate ci/results/feature_ledger.json from G18/G19/G20 (#34)",
    )
    generate_feature_ledger_p.set_defaults(func=cmd_generate_feature_ledger)

    generate_contact_sheet_p = sub.add_parser(
        "generate-contact-sheet",
        help="Stage 4.5: generate docs/witnesses/_contact_sheet.svg, the review surface (#32)",
    )
    generate_contact_sheet_p.set_defaults(func=cmd_generate_contact_sheet)

    init_p = sub.add_parser("init", help="Install Ligature-owned files into a target repo (chainlink #58)")
    init_p.add_argument("--mode", choices=["greenfield", "port"], required=True)
    init_p.add_argument("--name", help="project name (defaults to the workspace directory name)")
    init_p.set_defaults(func=cmd_init)

    migrate_p = sub.add_parser("migrate", help="Recover managed-file conflicts and version skew (chainlink #58)")
    migrate_p.add_argument("--upgrade", action="store_true", help="apply safe managed-file upgrades")
    migrate_p.add_argument("--prune", action="store_true", help="remove obsolete unmodified managed files")
    migrate_p.add_argument("--force", action="append", default=[], metavar="PATH", help="explicitly overwrite one managed file")
    migrate_p.add_argument("--assumptions", action="store_true", help="migrate legacy composite assumption_refs to registry IDs (chainlink #59 phase C)")
    migrate_p.add_argument("--apply", action="store_true", help="with --assumptions, write the rewrites (requires --reviewer)")
    migrate_p.add_argument("--reviewer", help="human identity triggering an --apply rewrite")
    migrate_p.add_argument("--json", action="store_true", help="emit the machine-readable migration audit result (chainlink #117)")
    migrate_p.set_defaults(func=cmd_migrate)

    doctor_p = sub.add_parser(
        "doctor",
        help="Capability manifest + installed-file/version diagnostics; `doctor acceptance` checks OS separation (chainlink #285)",
    )
    doctor_p.add_argument(
        "section", nargs="?", choices=["acceptance"], default=None,
        help="`acceptance`: report writable policy/descriptor/ledger files, same-user verifier runs and SSH_AUTH_SOCK exposure",
    )
    doctor_p.add_argument(
        "--strict", action="store_true",
        help="with `doctor acceptance`, exit 1 when any separation finding is reported",
    )
    doctor_p.add_argument(
        "--policy", default=None,
        help="with `doctor acceptance`, the workspace-relative acceptance policy to inspect",
    )
    doctor_p.add_argument(
        "--json", action="store_true",
        help="with `doctor acceptance`, emit the report as JSON",
    )
    doctor_p.add_argument(
        "--role", choices=list(acceptance_policy.ROLE_NAMES), default=None,
        help="with `doctor acceptance`, check the author, verifier or owner role profile (chainlink #303)",
    )
    doctor_p.set_defaults(func=cmd_doctor)

    version_p = sub.add_parser(
        "version",
        help="Report the product version and executable build identity (chainlink #57)",
    )
    version_p.add_argument(
        "--verify",
        action="store_true",
        help="recompute and verify the packaged build's own content hash, schemas and interpreter contract",
    )
    version_p.set_defaults(func=cmd_version)

    toolchain_p = sub.add_parser(
        "toolchain",
        help=(
            "Inspect tested verifier/compiler matrix entries and resolve reproducible "
            "per-project-root Nix toolchains (chainlink #174)"
        ),
        description=(
            "Inspect the exact verifier, Rust, solver/support-tool and platform pins this "
            "Ligature build was tested with, and resolve a project root's selection to a "
            "lockable Nix source identity. Read-only: no workspace file is written and Nix "
            "is never invoked."
        ),
    )
    toolchain_sub = toolchain_p.add_subparsers(dest="toolchain_action", required=True)
    toolchain_list_p = toolchain_sub.add_parser(
        "list",
        help="List the tested verifier/toolchain matrix",
        description="Print every entry with its platform, coverage classes, selection state and exclusions.",
    )
    toolchain_list_p.add_argument("--json", action="store_true", help="emit the versioned matrix summary JSON")
    toolchain_list_p.add_argument(
        "--verbose",
        action="store_true",
        help="include per-entry evidence links and exclusions in the text output",
    )
    toolchain_list_p.set_defaults(func=cmd_toolchain)
    toolchain_show_p = toolchain_sub.add_parser(
        "show",
        help="Show one tested matrix entry by id",
        description="Print one matrix entry, including its lock/source identity and retained evidence.",
    )
    toolchain_show_p.add_argument("entry_id", metavar="ENTRY-ID", help="entry id printed by `toolchain list --json`")
    toolchain_show_p.add_argument("--json", action="store_true", help="emit the versioned entry JSON")
    toolchain_show_p.set_defaults(func=cmd_toolchain)
    toolchain_plan_p = toolchain_sub.add_parser(
        "plan",
        help="Resolve a project root's toolchain selection to exact pins",
        description=(
            "Resolve the descriptor's toolchains[] selection (or an explicit --entry) to the "
            "tested matrix entry, Creusot/creusot-std pair check, source identity and Nix lock."
        ),
    )
    toolchain_plan_p.add_argument("--root", default=".", metavar="PATH", help="workspace-relative project root (default: .)")
    toolchain_plan_p.add_argument("--verifier", choices=["kani", "creusot", "verus"], help="filter/verify the selected verifier")
    toolchain_plan_p.add_argument("--entry", metavar="ENTRY-ID", help="select this matrix entry directly instead of a descriptor selection")
    toolchain_plan_p.add_argument("--json", action="store_true", help="emit the versioned toolchain plan JSON")
    toolchain_plan_p.set_defaults(func=cmd_toolchain)
    toolchain_lock_p = toolchain_sub.add_parser(
        "lock",
        help="Print a matrix entry's lockable Nix source/input identity",
        description=(
            "Print the flake inputs, lock document and lock id a project commits to reproduce "
            "this toolchain. Extra project inputs are allowed when comparing with `toolchain check`."
        ),
    )
    toolchain_lock_p.add_argument("--root", default=".", metavar="PATH", help="workspace-relative project root (default: .)")
    toolchain_lock_p.add_argument("--verifier", choices=["kani", "creusot", "verus"], help="filter/verify the selected verifier")
    toolchain_lock_p.add_argument("--entry", metavar="ENTRY-ID", help="select this matrix entry directly instead of a descriptor selection")
    toolchain_lock_p.set_defaults(func=cmd_toolchain)
    toolchain_check_p = toolchain_sub.add_parser(
        "check",
        help="Validate descriptor toolchain selections and optional committed flake.lock files",
        description=(
            "Recheck every descriptor toolchains[] selection against the bundled matrix, "
            "including exact Creusot/creusot-std pair compatibility, source identity and any "
            "declared lockfile. Read-only."
        ),
    )
    toolchain_check_p.add_argument("--json", action="store_true", help="emit the versioned toolchain check JSON")
    toolchain_check_p.set_defaults(func=cmd_toolchain)

    schema_p = sub.add_parser(
        "schema",
        help="Inspect or export JSON Schemas shipped with this offline Ligature build",
        description=(
            "Inspect the exact JSON Schemas packaged with this Ligature build. "
            "No checkout or network access is required."
        ),
    )
    schema_sub = schema_p.add_subparsers(dest="schema_action", required=True)
    schema_list_p = schema_sub.add_parser(
        "list",
        help="List bundled schemas and their hashes",
        description="List JSON Schemas shipped in this Ligature build, with versions, hashes, and build identity.",
    )
    schema_list_p.add_argument("--json", action="store_true", help="emit the versioned schema catalog JSON")
    schema_list_p.set_defaults(func=cmd_schema)
    schema_show_p = schema_sub.add_parser(
        "show",
        help="Inspect one bundled schema by catalog name",
        description="Print the exact bundled schema and any related bundled schema documents.",
    )
    schema_show_p.add_argument("name", help="schema name printed by schema list, such as closure-profile")
    schema_show_p.add_argument("--json", action="store_true", help="emit a versioned schema export envelope")
    schema_show_p.set_defaults(func=cmd_schema)
    schema_export_p = schema_sub.add_parser(
        "export",
        help="Write a self-contained versioned schema export",
        description="Export an offline, self-contained schema envelope pinned to this build's identity and schema hashes.",
    )
    schema_export_p.add_argument("name", help="schema name printed by schema list")
    schema_export_p.add_argument("--output", type=Path, required=True, help="new output path; existing paths are refused")
    schema_export_p.set_defaults(func=cmd_schema)

    contract_p = sub.add_parser(
        "contract",
        help="Print the CLI contract bundled with this executable (#167)",
        description=(
            "Print the exact per-command CLI contract shipped in this executable. "
            "No checkout or network access is required."
        ),
    )
    contract_p.add_argument(
        "--json",
        action="store_true",
        help="emit the versioned ligature.cli-contract.v1 document",
    )
    contract_p.set_defaults(func=cmd_contract)

    status_p = sub.add_parser(
        "status",
        description=(
            "Project-state validation uses each crate's declared specs_search_root "
            "when resolving concept references."
        ),
        help=(
            "Project state and gates; concept references resolve under each crate's declared "
            "specs_search_root (chainlink #56/#149); recorded Kani state is read cheaply by default"
        ),
    )
    status_p.add_argument("--json", action="store_true", help="emit schemas/project-state.schema.json JSON")
    status_p.add_argument(
        "--revalidate",
        action="store_true",
        help=(
            "rerun recorded Kani harnesses through G14; this can take minutes and several GB "
            "per harness. Default status checks recorded source/harness hashes without running Kani"
        ),
    )
    status_p.add_argument(
        "--issue",
        type=int,
        default=None,
        metavar="N",
        help=(
            "issue this run is about (chainlink #114). The three read-only surfaces "
            "(status/check/write-set-check) all take it and all mean the same thing: only write "
            "grants recorded for THIS issue are honored. Omit it and no grant is consulted -- a "
            "grant is scoped to one issue, and this check must be told which one"
        ),
    )
    status_p.set_defaults(func=cmd_status)

    check_p = sub.add_parser(
        "check",
        description=(
            "Consolidated checks use each crate's declared specs_search_root when "
            "resolving concept references."
        ),
        help=(
            "Read-only consolidated gate run + next action; concept references use each crate's "
            "declared specs_search_root (chainlink #56/#149); G14 reruns recorded Kani harnesses, "
            "which can take minutes and several GB per harness"
        ),
    )
    check_p.add_argument("--json", action="store_true", help="emit schemas/consolidated-check.schema.json JSON")
    check_p.add_argument("next", nargs="?", help="print only the recommended next action")
    check_p.add_argument(
        "--no-revalidate",
        action="store_true",
        help=(
            "read recorded Kani evidence without rerunning it (chainlink #227). Release-prep "
            "cross-release diffs use this so the comparison isolates policy from verifier availability"
        ),
    )
    check_p.add_argument(
        "--issue",
        type=int,
        default=None,
        metavar="N",
        help=(
            "issue this run is about (chainlink #114): only write grants recorded for THIS issue "
            "are honored by the write-set finding. Omitted, no grant is consulted"
        ),
    )
    check_p.set_defaults(func=cmd_check)

    write_set_p = sub.add_parser(
        "write-set-check",
        help="Read-only write-set conformance report: files outside allowed_roots / inside protected_roots (chainlink #77)",
    )
    write_set_p.add_argument("--json", action="store_true", help="emit the versioned JSON write-set report")
    write_set_p.add_argument(
        "--issue",
        type=int,
        default=None,
        metavar="N",
        help=(
            "issue this run is about (chainlink #114): a write grant authorizes its own issue "
            "only, so name it to consume the records in ci/results/protected-writes.jsonl issued "
            "for it. Omitted, no grant is consulted and a protected write with no other "
            "declaration vouching for it is the blocking protected-write violation it always was. "
            "Every record read is reported with the status that says why it did or did not "
            "authorize (active, expired, not-yet-issued, other-issue, unverified-issuer, "
            "duplicate, no-issue-named, ledger-protected)"
        ),
    )
    write_set_p.set_defaults(func=cmd_write_set_check)

    authorize_write_p = sub.add_parser(
        "authorize-write",
        help=(
            "Record one issue-scoped capability authorizing a single sanctioned write into a "
            "declared protected root (chainlink #114) -- a human checkpoint, or an identity the "
            "descriptor whitelists in write_set.authorized_supervisors"
        ),
    )
    authorize_write_p.add_argument(
        "--issue",
        type=int,
        required=True,
        metavar="N",
        help="the issue this grant is scoped to (positive integer, required): write-set-check consumes it only for this issue",
    )
    authorize_write_p.add_argument(
        "--path",
        required=True,
        metavar="P",
        help=(
            "workspace-relative exact path (ci/manifest/WP-114.json) or explicitly bounded pattern "
            "(ci/manifest/WP-114.*.json) the grant covers. Refused when it is absolute, contains "
            "'..', names a directory, matches every path, is already under allowed_roots, or names "
            "nothing a declared protected_roots pattern covers -- a grant cannot widen allowed_roots"
        ),
    )
    authorize_write_p.add_argument(
        "--op",
        required=True,
        choices=list(write_authorization.WRITE_OPERATIONS),
        help=(
            "write: create or replace this path's content -- the only operation write-set-check "
            "consumes, because a file's presence is what it can observe. delete: authorize "
            "removing the granted path, recorded for the audit trail; it can never make an existing "
            "file clean"
        ),
    )
    authorize_write_p.add_argument(
        "--issuer",
        required=True,
        metavar="NAME",
        help=(
            "the named identity issuing this grant -- no default, no LLM-supplied value. A "
            "grant with no named issuer is not a capability record"
        ),
    )
    authorize_write_p.add_argument(
        "--issuer-kind",
        choices=list(write_authorization.ISSUER_KINDS),
        default=write_authorization.ISSUER_KIND_HUMAN,
        help=(
            "human (default): a human checkpoint exactly like approve/accept-policy/record-ruling, "
            "which an agent must never run on a human's behalf. supervisor: the automation lane, "
            "reachable only for an identity the descriptor declares in "
            "write_set.authorized_supervisors, and re-verified by write-set-check every time it "
            "honors the record. verifier-agent: the stage-acceptance lane (chainlink #283), "
            "reachable only for an identity in write_set.authorized_verifiers, one-shot only, "
            "inside specs/ or evidence/, and only with --verification pointing at a passing "
            "verification record under the current signed acceptance policy"
        ),
    )
    authorize_write_p.add_argument(
        "--verification",
        type=Path,
        default=None,
        metavar="PATH",
        help=(
            "the verification record (ci/results/verifications/<VR-id>.json) that authorizes a "
            "verifier-agent grant: it must pass, name the same artifact path and issuer, and carry "
            "the current signed policy hash. Required for --issuer-kind verifier-agent"
        ),
    )
    authorize_write_p.add_argument(
        "--ttl",
        type=int,
        default=write_authorization.DEFAULT_TTL_SECONDS,
        metavar="SECONDS",
        help=(
            f"how long the grant authorizes a write, in seconds (default {write_authorization.DEFAULT_TTL_SECONDS}, "
            f"ceiling {write_authorization.MAX_TTL_SECONDS}). expires_at is issued_at + ttl and the "
            "consumer recomputes that relation, so a grant cannot outlive its TTL"
        ),
    )
    authorize_write_p.add_argument(
        "--one-shot",
        action="store_true",
        help=(
            "bind one exact file rather than a standing grant for the TTL (refused on a pattern "
            "path, which authorizes as many writes as its TTL allows). write-set-check reports the "
            "write it authorized as `spent`: that is an attribution, not a counter -- a workspace "
            "snapshot counts no edits to that file, so the TTL is what bounds the attribution. "
            "Issue a further grant for further sanctioned writes; each is its own record"
        ),
    )
    authorize_write_p.add_argument(
        "--note",
        default=None,
        help=(
            "free-text audit metadata, recorded and never read back as authority: no prose field "
            "is consulted when deciding whether a grant authorizes a write, and it is excluded from "
            "the grant id so it cannot invalidate a real record either. A verifier-agent grant is "
            "the one exception: its note must cite the --verification record id the grant relies "
            "on, which is how the reader knows which passing record backs it (chainlink #286)"
        ),
    )
    authorize_write_p.add_argument(
        "--issued-at",
        default=None,
        metavar="TIMESTAMP",
        help=(
            "ISO-8601 timestamp with a UTC offset (2026-10-03T12:00:00+00:00) to record as "
            "issued_at; defaults to now, and a timestamp in the future is refused. Present so a "
            "re-run of the issuing command is idempotent (the grant id is a hash of the binding) "
            "and an expiring grant is reproducible"
        ),
    )
    authorize_write_p.add_argument(
        "--json",
        action="store_true",
        help="emit the grant record itself (the line appended to ci/results/protected-writes.jsonl)",
    )
    authorize_write_p.set_defaults(func=cmd_authorize_write)

    scaffold_crate_p = sub.add_parser(
        "scaffold-crate",
        help=(
            "Write a missing crate's Cargo.toml and canonical src/lib.rs, deterministically, "
            "from the project descriptor (chainlink #115) -- the generator half of #114's "
            "capability record. The manifest write is protected and requires an active "
            "issue-scoped grant; the skeleton is inside allowed_roots and needs none"
        ),
    )
    scaffold_crate_p.add_argument(
        "--issue",
        type=int,
        required=True,
        metavar="N",
        help=(
            "the issue this scaffold is for (positive integer, required): the capability record "
            "authorizing the Cargo.toml write is scoped to one issue, so this is the same "
            "--issue that record was issued for"
        ),
    )
    scaffold_crate_p.add_argument(
        "--crate",
        required=True,
        metavar="NAME",
        help=(
            "the crate to scaffold, as this workspace's project descriptor declares it -- either "
            "the crate_dir (rust/date-creusot-core) or its final segment (date-creusot-core). "
            "Refused when it names no declared crate, names two alike, is absolute, contains "
            "'..' or a glob character, or resolves outside the workspace: the scaffold's content "
            "and its grant target are both derived from the declaration, so an undeclared crate "
            "has neither"
        ),
    )
    scaffold_crate_p.add_argument(
        "--grant-id",
        default=None,
        metavar="GW-ID",
        help=(
            "pin which capability record must authorize this scaffold. Optional, and a check "
            "rather than a filter: when several records could cover the manifest, naming one "
            "records the operator's intent, and a mismatch is refused rather than silently "
            "substituted"
        ),
    )
    scaffold_crate_p.add_argument(
        "--json",
        action="store_true",
        help="emit the versioned scaffold receipt (docs/scaffold-receipt-schema.json)",
    )
    scaffold_crate_p.set_defaults(func=cmd_scaffold_crate)

    configure_crate_p = sub.add_parser(
        "configure-crate",
        help=(
            "apply a declared typed profile to an existing crate manifest; "
            "the cargo-verus profile requires an exact issue-scoped write grant and runs Verus validation"
        ),
    )
    configure_crate_p.add_argument(
        "--issue", type=int, required=True, metavar="N",
        help="issue the exact crate Cargo.toml write grant is scoped to",
    )
    configure_crate_p.add_argument(
        "--crate", required=True, metavar="NAME",
        help="existing crate declared in project-descriptor.json (crate_dir or unique basename)",
    )
    configure_crate_p.add_argument(
        "--profile", required=True, choices=sorted(configure_crate_profile.PROFILES), metavar="PROFILE",
        help=(
            "versioned typed profile to apply; cargo-verus, cargo-creusot and cargo-kani are "
            "derived from the descriptor's tested toolchain selection; Verus prints per-crate "
            "verify/build progress to stderr"
        ),
    )
    configure_crate_p.add_argument(
        "--grant-id", default=None, metavar="GW-ID",
        help="require this exact active issue/path write-grant id for the crate manifest",
    )
    configure_crate_p.add_argument(
        "--creusot-std-path", default=None, metavar="PATH",
        help=(
            "for cargo-creusot, use this creusot-std source directory for the "
            "[patch.crates-io] entry instead of the selected matrix wrapper's share/creusot-std"
        ),
    )
    configure_crate_p.add_argument(
        "--json", action="store_true",
        help="emit the versioned profile audit event or a structured refusal",
    )
    configure_crate_p.set_defaults(func=cmd_configure_crate)

    cargo_profile_p = sub.add_parser(
        "configure-cargo-profile",
        help=(
            "merge typed Cargo profile settings into the workspace-root Cargo.toml; "
            "requires an exact issue-scoped write grant"
        ),
    )
    cargo_profile_p.add_argument(
        "--issue", type=int, required=True, metavar="N",
        help="issue the exact Cargo.toml write grant is scoped to",
    )
    cargo_profile_p.add_argument(
        "--profile", required=True, metavar="NAME",
        help="Cargo profile table to update, such as release, dev, test, or a custom name",
    )
    cargo_profile_p.add_argument(
        "--inherits", default=None, metavar="NAME",
        help="set a custom profile's inherited profile",
    )
    cargo_profile_p.add_argument(
        "--opt-level", default=None, type=configure_cargo_profile.parse_opt_level,
        metavar="0|1|2|3|s|z", help="Cargo optimization level (integer or size mode)",
    )
    cargo_profile_p.add_argument(
        "--debug", default=None, type=configure_cargo_profile.parse_debug,
        metavar="BOOL|0|1|2", help="debug info as a boolean or Cargo debug level 0, 1, or 2",
    )
    cargo_profile_p.add_argument(
        "--split-debuginfo", default=None,
        help="Cargo split-debuginfo mode",
    )
    cargo_profile_p.add_argument(
        "--strip", default=None, type=configure_cargo_profile.parse_bool_or_string_option,
        help="strip setting: off/on or none/debuginfo/symbols",
    )
    cargo_profile_p.add_argument(
        "--debug-assertions", default=None, action=argparse.BooleanOptionalAction,
        help="set or clear debug assertions",
    )
    cargo_profile_p.add_argument(
        "--overflow-checks", default=None, action=argparse.BooleanOptionalAction,
        help="set or clear integer overflow checks",
    )
    cargo_profile_p.add_argument(
        "--lto", default=None, type=configure_cargo_profile.parse_bool_or_string_option,
        help="link-time optimization: off/on, thin, or fat",
    )
    cargo_profile_p.add_argument(
        "--panic", default=None, help="panic strategy: unwind or abort",
    )
    cargo_profile_p.add_argument(
        "--incremental", default=None, action=argparse.BooleanOptionalAction,
        help="set or clear incremental compilation",
    )
    cargo_profile_p.add_argument(
        "--codegen-units", default=None, type=int, metavar="N",
        help="number of code generation units (1 through 256)",
    )
    cargo_profile_p.add_argument(
        "--rpath", default=None, action=argparse.BooleanOptionalAction,
        help="set or clear runtime path embedding",
    )
    cargo_profile_p.add_argument(
        "--grant-id", default=None, metavar="GW-ID",
        help="require this exact active grant id; it must authorize Cargo.toml for this issue",
    )
    cargo_profile_p.add_argument(
        "--json", action="store_true",
        help="emit the typed profile audit event or a structured refusal",
    )
    cargo_profile_p.set_defaults(func=cmd_configure_cargo_profile)

    generate_wp_p = sub.add_parser(
        "generate-work-package",
        help=WORK_PACKAGE_GENERATION_CAPABILITY,
        description=(
            f"{WORK_PACKAGE_GENERATION_CAPABILITY}; requires an exact issue-scoped protected-write grant"
        ),
    )
    generate_wp_p.add_argument("--plan", type=Path, default=None, help="required JSON or YAML Stage 7 plan")
    generate_wp_p.add_argument("--issue", type=int, default=None, metavar="N", help="required Chainlink issue; must match the plan and write grant")
    generate_wp_p.add_argument("--toolchain", default=None, metavar="VALUE", help="required pinned Rust toolchain for manifest provenance")
    generate_wp_p.add_argument("--target", default=None, metavar="TRIPLE", help="required target triple; must agree with selected interaction scopes")
    generate_wp_p.add_argument("--feature", action="append", default=[], metavar="NAME", help="enabled feature in this package configuration; repeatable")
    generate_wp_p.add_argument("--grant-id", default=None, metavar="GW-ID", help="require this exact active grant id")
    generate_wp_p.add_argument(
        "--regenerate",
        action="store_true",
        help=(
            "atomically replace this package's own existing generated manifest when the derived "
            "candidate differs; requires a fresh exact-path grant, the existing bytes to match the "
            "latest grant-backed generation event, and leaves the old bytes on any refusal "
            "(chainlink #164)"
        ),
    )
    generate_wp_p.add_argument(
        "--adopt-existing",
        action="store_true",
        help=(
            "record provenance for a legacy manifest with no prior generation event, only when its "
            "exact bytes equal the fully validated candidate; requires a fresh exact-path grant and "
            "never rewrites the manifest (chainlink #164)"
        ),
    )
    generate_wp_p.add_argument("--json", action="store_true", help="emit the protected-write audit result or a structured refusal")
    generate_wp_p.set_defaults(func=cmd_generate_work_package)

    migrate_wp_p = sub.add_parser(
        "migrate-work-package",
        help="grant-aware upgrade of legacy bare work-package function names",
        description=(
            "Qualify bare functions in the unique WP manifest for --issue using the crate "
            "selected by allowed_write_set; preserve all obligation and assurance data. "
            "Requires an exact-path protected-write grant and appends an audit event."
        ),
    )
    migrate_wp_p.add_argument("--upgrade", action="store_true", help="qualify legacy bare function names")
    migrate_wp_p.add_argument("--issue", type=int, required=True, metavar="N", help="issue declared by the target manifest")
    migrate_wp_p.add_argument("--grant-id", default=None, metavar="GW-ID", help="require this exact active grant")
    migrate_wp_p.add_argument("--json", action="store_true", help="emit the audit result or refusal")
    migrate_wp_p.set_defaults(func=cmd_migrate_work_package)

    gate_p = sub.add_parser(
        "gate",
        help=(
            "Cross-artifact gate runner: `gate <gate-id>` (docs/cli-contract.md §3); "
            "G14 reruns Kani and may take minutes and several GB per harness"
        ),
    )
    gate_p.add_argument("gate_id", choices=sorted(_GATE_VERBS), metavar="GATE-ID")
    gate_p.add_argument("--json", action="store_true", help="emit structured output for supported gates (currently g14)")
    gate_p.set_defaults(func=cmd_gate)

    report_p = sub.add_parser("report", help="Reporting commands: `report <report-id>` (docs/cli-contract.md §6)")
    report_p.add_argument("report_id", choices=sorted(_REPORT_VERBS), metavar="REPORT-ID")
    report_p.add_argument(
        "--no-write",
        action="store_true",
        help="(gold-set-measurement only) suppress writing the generated projection",
    )
    report_p.set_defaults(func=cmd_report)

    # Put the same contract pointer on every subcommand's own --help output;
    # users often discover an operation without first reading top-level help.
    # Append rather than overwrite: some commands (`draft`, `check-bridges`)
    # already carry a command-specific epilog, and replacing it would erase
    # the registry of draftable templates that `draft --help` is the
    # documented discovery surface for (chainlink #105).
    contract_pointer = (
        "Exit codes and JSON support are command-specific. "
        "Only commands whose usage lists --json accept it; "
        "run ligature contract [--json] for the bundled CLI contract."
    )
    for command_parser in registered_commands(parser).values():
        command_parser.epilog = (
            f"{command_parser.epilog.rstrip()}\n\n{contract_pointer}"
            if command_parser.epilog
            else contract_pointer
        )
    return parser


def registered_commands(parser: argparse.ArgumentParser | None = None) -> dict[str, argparse.ArgumentParser]:
    """The actual registered {subcommand name: its own sub-parser}, read off
    `build_parser()`'s own `argparse._SubParsersAction` rather than a
    hand-maintained list -- the same introspection argparse itself uses for
    shell-completion tooling. This is the single source of truth chainlink
    #55's inventory drift test checks the documented CLI contract against."""
    if parser is None:
        parser = build_parser()
    for action in parser._actions:  # noqa: SLF001 -- no public argparse API for this
        if isinstance(action, argparse._SubParsersAction):  # noqa: SLF001
            return dict(action.choices)
    raise AssertionError("parser has no subparsers action")


def main(argv: list[str]) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    # Chainlink #109: record whether `--descriptor` was actually supplied
    # before the default is filled in. A command cannot tell the two apart
    # afterwards, and a global flag that is accepted and then ignored is
    # worse than one that is rejected -- `doctor` uses this to decide
    # whether the descriptor in force is the installed one or the one the
    # operator named. Read as a plain attribute below so a caller that
    # forgets to fill it in fails loudly rather than silently dropping the
    # flag.
    args.descriptor_supplied = args.descriptor is not None
    if args.descriptor is None:
        args.descriptor = args.workspace / "project-descriptor.json"

    try:
        return args.func(args)
    except (PipelineError, ManifestInputError, SchemaError) as e:
        # One error surface for both: a bad argument (a missing/directory
        # manifest or receipt path, chainlink #83) and every other
        # fail-closed pipeline refusal print the same one line and exit 1,
        # never a Python traceback. A refusal that carries the shared
        # structured next_action also prints it (chainlink #237).
        print(f"error: {e}", file=sys.stderr)
        _print_next_action(getattr(e, "next_action", None))
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
