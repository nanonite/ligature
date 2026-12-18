# ligature

`ligature` is a CLI for porting a codebase to Rust with LLM help, without
letting the LLM decide whether its own work is correct.

LLMs draft the specifications: evidence, concepts, contracts, and the
**reliance graph**, which records what each component relies on from each
other component. Deterministic gates then check those drafts, a human
approves them, and a hash-pinned work-package manifest freezes the write set
so that implementation work cannot quietly weaken a spec. A verification
shortfall becomes a change request and goes back into the loop. Nothing
downstream patches around it.

> **Scope:** ligature has only been tested on **C++ → Rust** ports. The
> approach (reliance graphs, a determinism boundary between LLM proposals and
> mechanical gates, human promotion checkpoints, change-request feedback)
> doesn't depend on either language and could be extended to other
> source/target pairs. This repository **does not support** other languages.

> **Core design rule: derive it, don't ask for it.** Wherever Ligature needs a
> fact about a proof (its input domain, its assumptions, the version that
> produced it, what it covers), the fact must be read or recomputed from the
> verifier's own output or from a hashed artifact by a deterministic step. A
> human statement is a last resort, and it is never silently equivalent to a
> derived value. Where the pinned verifier does not expose a fact, the answer is
> to improve the reader (or to refuse and say what is missing), not to accept a
> typed claim as if it were evidence. Where a human claim is unavoidable it is
> recorded as a claim and is auditable (who declared it, against what), and the
> report must not present it as machine-verified. The current exception is a
> Verus proof's input domain (chainlink #246): the pinned Verus `--output-json`
> carries no `requires` clause, so a declared `--verus-input-domain` is a human
> claim that G14 compares with the manifest but cannot re-derive, unlike Kani,
> whose scope is the harness Ligature hashes and G14 recomputes. Closing that
> gap with a machine reader is preferred over extending the human path.

## Workflow

```mermaid
flowchart TD
  subgraph LLM["LLM side: proposes, non-normative"]
    S0["Stage 0: Evidence intake"] --> S12["Stages 1–2: Concepts & intra-concept contracts"]
    S12 --> S3["Stage 3: Interactions, reliance edges,<br/>bridge & witness specs"]
  end

  S3 --> H1{{"Human checkpoint<br/>ligature approve"}}
  H1 --> S4["Stage 4: Adjudication<br/>deterministic gates (G1–G18), no LLM"]
  S4 -->|pass| P45["Stage 4.5: Promotion<br/>detached receipt + artifact manifest"]
  P45 --> S7["Stage 7: Work-package manifest<br/>write set frozen, gate code hash-pinned"]
  S7 --> IMPL["Implementation<br/>one issue → one worktree → one PR<br/>suppliers before callers"]
  IMPL --> S8A["Stage 8A: Implementation verification<br/>call sites, bridges, R1/G16, witnesses"]
  S8A --> S8B["Stage 8B: Acceptance<br/>differential testing vs. C++ original"]
  S8B --> S8C["Stage 8C: Release closure (G14)<br/>closure_kind or degradation record"]

  S4 -->|fail| FB["Findings & change requests"]
  S8A -.->|unprovable / missing contract| FB
  S8C -.->|shortfall / drift| FB
  FB -.->|targeted evidence backfill| S0

  classDef llm fill:#fdf1e3,stroke:#c77b30;
  classDef det fill:#e6f0fb,stroke:#3a6ea5;
  classDef fb fill:#fbe7e7,stroke:#b03a3a;
  class S0,S12,S3 llm;
  class S4,P45,S7,S8A,S8C det;
  class FB fb;
```

Everything below the human checkpoint is deterministic. No gate ever calls an
LLM, because a gate that could ask an LLM "does this look right?" would let the
LLM's own proposals certify themselves. The feedback edges carry the loop:
gate failures, unprovable obligations, and closure shortfalls all become
change requests that re-enter at Stage 0 with targeted evidence.

Stages 5 (stub emission) and 6 (attach gate) are designed but not yet
implemented. They're left out of the diagram above.

## Quick start

ligature ships as a single Python zipapp, `ligature.pyz`. You copy it into
your own port workspace and run it there. Requires Python ≥ 3.10 with
`jsonschema` and `PyYAML` installed (`tomli` is also required on Python 3.10).

1. Get `ligature.pyz`. Either copy the published build from
     [`releases/v1.8.0/`](releases/v1.8.0/) (check it with
   `sha256sum -c SHA256SUMS`; `PROVENANCE.json` records the exact source
   commit), or build it yourself from this checkout:

   ```sh
   pip install -r requirements.txt
   python3 scripts/build_zipapp.py --out dist   # writes dist/ligature.pyz
   ```

2. Bootstrap your workspace and follow `check`'s next action:

   ```sh
   cd <your-port-workspace>
   python3 ligature.pyz init --mode port
   python3 ligature.pyz check        # read-only status + next action
   ```

`init` writes a `project-descriptor.json` with placeholder values such as
`<path-to-cpp-source-repository>`. Replace them with your own paths and
settings. ligature never assumes any machine-specific location. The LLM
backend is also set there and is pluggable (`claude -p`, `codex exec`,
`opencode run`, or a manual mode).

## Further reading

- [`docs/mode-p-cli-flow.md`](docs/mode-p-cli-flow.md): every CLI command mapped to its stage
- [`docs/cli-contract.md`](docs/cli-contract.md): command grammar and semantics
- [`docs/trust-and-compatibility-boundaries.md`](docs/trust-and-compatibility-boundaries.md): read/write authority
- [`docs/packaging.md`](docs/packaging.md): build, attestation and release provenance
- [`docs/release-process.md`](docs/release-process.md): release checklist, cross-release behavior diff, and the breaking-change policy
- [`docs/verifier-compatibility.md`](docs/verifier-compatibility.md): tested verifier/toolchain matrix and reproducible per-root Nix selections
- [`plan.md`](plan.md): full design rationale
- `vendor/concept-to-code`: the concept/contract skill that covers layers 1–2 (git submodule)

## License

Ligature is source-available for noncommercial use. The software uses
[PolyForm Noncommercial 1.0.0](LICENSES/PolyForm-Noncommercial-1.0.0.txt).
Original documentation and other content use
[CC BY-NC 4.0](LICENSES/CC-BY-NC-4.0.txt).

See [LICENSE](LICENSE) for coverage and exceptions, or
[request a commercial license](COMMERCIAL-LICENSING.md).
Third-party materials, including `vendor/concept-to-code`, retain their own terms.
