# Unification Plan: Semantic Co-Design (`scd`)

This plan turns the five overlapping compiler/runtime stacks in this repository into **one cohesive, general framework (`scd`)** anchored on `tool/`'s verified architecture—pure first-order core, freestanding zero-import WebAssembly, algebraic effect roles, and the multi-rung verification ladder—while absorbing the real-world value model, data structures, and application drivers from `example/` and the static-library generation from `experiments/patterns/`.

See [FRAMEWORK.md](FRAMEWORK.md) for the lineage analysis and strategic rationale.

---

## 1. Non-Negotiable Architectural Invariants

Every phase of this unification must preserve five properties that distinguish this codebase from ordinary frameworks:

1. **Zero-import deterministic core.** The compiled WASM step module imports nothing (no clock, no entropy, no I/O, no heap allocator). Everything nondeterministic enters as a typed event and leaves as a typed effect.
2. **Independent semantic reference.** Ordinary first-order Shen (executed in `shen-jit`) remains the canonical reference semantics, with Maude as the independent equational/model-checking target. Any future surface DSL compiles to the same Core AST so it inherits all rungs automatically.
3. **Zero domain logic in drivers.** Host drivers implement transport, persistence, framing, and cryptographic/OS primitives only. Any driver that knows what an approval, fill, lease, or unhealthy backend *means* is a defect.
4. **Teeth at every rung.** Every new compiler pass, capability, target, or verifier ships with seeded mutants / negative controls that *must* be rejected.
5. **No broken gates during migration.** All existing `nix flake check` targets (`wasm-step`, `hegel-step`, `real-host`, `packed-node`, `solo5*`, `staged-examples`, `native-replay`, `book-projections`, `unkernel-probe`) stay green at every commit.

---

## 2. Target Package Layout & Compatibility

We introduce a clean top-level package `scd/` and keep `tool/` as a thin compatibility shim until migration completes (so `python3 -m tool ...` and all existing flake checks continue working unchanged).

```
scd/
├── __main__.py                 # Unified CLI: check | build | cogen | run | judge | replay
├── core/
│   ├── ast.py                  # Canonical first-order Core AST (Shen reader + future DSL seam)
│   ├── schema.py               # Schema v2: records, variants, bounded bytes, map/queue/set
│   ├── bta.py                  # Offline Binding-Time Analysis (S/D annotations, lift, memo)
│   ├── cogen.py                # Direct generating extension (2nd/3rd Futamura projections)
│   ├── pe.py                   # Online partial evaluator (evolved from tool/pe.py)
│   ├── ir.py                   # Normalized structured IR + live scratch-bounds pass (from specializer/backend.py)
│   ├── report.py               # Specialization report + signed ownership receipt
│   └── shen_ref.py             # Independent shen-jit reference runner (from tool/shen.py)
├── targets/
│   ├── c11.py                  # C11 lowering + shared library / CLI executable
│   ├── abi.c.in                # Linear-memory binary ABI v2 (native + freestanding wasm32)
│   ├── wasm.py                 # Zero-import wasm32 linker + wasmtime runner (from tool/wasm.py)
│   ├── solo5.py                # Solo5 unikernel target (from tool/solo5/)
│   ├── static_lib.py           # Header + C + lib*.a emitter (replaces experiments/patterns/gof/build.py)
│   └── maude.py                # Maude translator + bounded search (from tool/maude.py)
├── roles/
│   ├── protocol.py             # Capability protocol: schemas + sim_handler + host_driver + conformance_rules
│   ├── builtin/                # disk, net, timer, clock, output (refactored from tool/sim & tool/host)
│   └── app/                    # exchange_session, sql_tx, http_server, packet_io, bgp_peer, remote_outbox
├── verify/
│   ├── sim.py                  # Role-driven deterministic World + sim-trace/2 (from tool/sim/)
│   ├── hegel.py                # Hegel schedule/fault generator & shrinker (from tool/sim/hegel.py)
│   ├── check.py                # Refinement, invariant evaluation, and mutant teeth runner
│   ├── conform.py              # Post-hoc WAL causality, refinement & invariant judge (from tool/host/conform.py)
│   └── export_trace.py         # Closed-loop exporter: failing WAL logs → replayable sim-trace/2
├── host/
│   ├── wal.py                  # Checksummed append-only WAL with torn-tail handling (from tool/host/wal.py)
│   ├── runtime.py              # Generic role-driven OS process host (from tool/host/)
│   └── pack.py                 # Release bundle + NixOS service packaging (from tool/host/pack.py)
└── stdlib/
    ├── accepted_job/           # Idempotent command + configurable cancellation policy
    ├── outbox/                 # Local-atomic vs. remote-deduplicated with retention window
    ├── lease_ownership/        # Active/standby lease & failover (from router-nlb)
    ├── double_entry_ledger/    # Conservation & reservation invariants (from trading-engine)
    └── quorum_approval/        # Monotonic quorum + rejection precedence (from webapp)
```

---

## 3. Core Technical Specifications

### 3.1 Schema v2 (`scd/core/schema.py`)

Backward-compatible superset of `tool/schema.py`. All existing v1 manifests (`"num"`, `"sym"`, `"bool"`, lists, `{"capacity": N, "of": T}`) remain valid.

New shape constructors:

| Shape | Manifest Syntax | Shen Reference Value | C / WASM Lowered Layout |
|---|---|---|---|
| **Record** | `{"record": {"price": "num", "side": "sym"}}` | Fixed-order list `[Price Side]` (or generated field accessors `rec.price`) | Packed struct fields in declaration order |
| **Variant** | `{"variant": {"idle": [], "writing": ["num", "num"]}}` | Tagged list `[Tag Field...]` | 1-word tag (`sym` code) + max-variant-width payload words |
| **Bounded Bytes / String** | `{"bytes": 64}` / `{"str": 64}` | Shen string / byte list | Fixed-size `(uint32_t len, uint8_t data[max_len])` in linear memory |
| **Bounded Map** | `{"map": {"key": K, "val": V, "capacity": N}}` | Pure functional alist / ordered pairs | Static-capacity open-addressed hash table (`next_pow2(2*N)` slots, FNV-1a/Wyhash over key words, $O(1)$ lookup/insert/delete) |
| **Bounded Queue** | `{"queue": {"of": T, "capacity": N}}` | Pure Shen list | Fixed-capacity ring buffer `(head, len, items[N])` |
| **Bounded Set** | `{"set": {"of": K, "capacity": N}}` | Pure Shen list | Map with unit value |

**Key design rule:** Collection operations (`map.get`, `map.put`, `map.del`, `map.has`, `map.fold`, `queue.push`, `queue.pop`) are **first-class primitives** in `scd/core/pe.py`.
- In `shen-jit` and Maude, a tiny 40-line prelude defines them as pure functional list operations.
- In `scd/core/pe.py` + `ir.py`, they lower directly to $O(1)$ array/hash-table operations on dedicated scratch/state banks—solving the Knuth data-structure bottleneck without changing the specification's pure functional meaning.

### 3.2 Linear-Memory Binary ABI v2 (`scd/targets/abi.c.in`, `scd/targets/wasm.py`)

Preserve the exact 5 freestanding WASM exports (`memory`, `node_in`, `node_out`, `node_call`, `node_failure`) and add `node_abi_version() -> 2`.

- **Wire format (little-endian, deterministic, zero-allocation):**
  - `wasm_in` holds: `[state_words | event_tag | event_words | byte_arena_len | byte_arena...]`
  - `wasm_out` holds: `[new_state_words | effect_count | (effect_tag, effect_words)... | byte_arena_len | byte_arena...]`
  - Every `{"bytes": M}` or `{"str": M}` field in the fixed word section stores a packed `(offset: u32, length: u32)` slice handle into the trailing `byte_arena`, bounds-checked on every read/write.
- **Compatibility:** Manifests with `"abi": 1` (or omitted) continue using the flat `int64_t[]` layout verbatim. Manifests using `bytes`, `str`, or `map` select `"abi": 2`.

### 3.3 Partial Evaluator & IR Upgrades (`scd/core/pe.py`, `scd/core/ir.py`)

1. **Live scratch-bounds inference (`ir.py`):**
   - Statically track the maximum index written/read per scratch bank (or emit dynamic high-water-mark clearing instead of `memset(bank, 0, 65536 * 8)`). Eliminates the 42× decoder slowdown measured in [benchmarks/README.md](file:///Users/reuben/projects/semantic-co-design/benchmarks/README.md).
2. **Static-config specialization (`pe.py`):**
   - Support manifest-level `"static": {...}` bindings (like `example/trading-engine/manifest.json`'s entry tags and `experiments/patterns/`'s JSON profiles) directly in `node.json`, folded before event dispatch.
3. **Specialization report & ownership receipt (`report.py`):**
   - Every `scd build` emits `<name>.report.json`:
     - Static parameters folded vs. remaining dynamic
     - Recursive specialization points: specialized vs. widened (and why)
     - Residual IR node count, slot count, scratch bank sizes, WASM byte size
     - Ownership receipt: SHA-256 of every source file, manifest, compiler version, schema version, and linked capability driver.
4. **Surface DSL seam (`ast.py`):**
   - `pe.py` operates strictly on `CoreAST` (`Define`, `Clause`, `Call`, `Let`, `If`, `Prim`, `Lit`, `Var`). Today, `ast.py` parses Shen; later, a typed surface DSL (e.g., ML/Rust-like record/match syntax) can target `CoreAST` without touching the specializer, simulator, or conformance judge.

### 3.4 Modal Sequent Types (`(code A)`) & Direct `cogen` (`scd/core/stage.shen`, `scd/core/bta.py`, `scd/core/cogen.py`)

This gives `scd` the full operational power of the **2nd and 3rd Futamura projections**—turning any small domain interpreter into a standalone, tagless compiler—without paying the self-application tax (language restriction, online blowup, and double-encoding fragility from 1985-style `mix(mix, mix)`), while finally leveraging **Shen's programmable sequent-calculus type checker (`(tc +)`)**:

1. **Modal Staging in Shen Sequent Calculus (`stage.shen`):** Following Davies & Pfenning (1996), Binding-Time Analysis *is* a modal type system (`A` = static / stage 0; `(code A)` = residual expression producing `A` at stage 1). Encoding the dual-context staging rules, `lift : A --> (code A)`, and stage-safe combinators as a Shen `datatype` lets `shen-jit` (`(tc +)`) verify stage separation, tagless specialization (no leftover runtime type tags), and static domain/capability preconditions before codegen ever runs.
2. **Clean Division of Labor (Sequent Types + `ir.py`/`pe.py`):**
   - **Shen sequent types (`(tc +)`)** enforce stage discipline, tagless well-typedness of generated code, and statically provable invariants.
   - **`scd/core/pe.py` & `ir.py`** handle the two things sequent types do *not* give for free: **termination/widening** (`widen=k`, specialization-point memoization) and **sharing / `let`-insertion** (hash-consed CSE per scope, use-count slot binding, and `Split` joins).
3. **Offline BTA + Direct Generating Extension (`bta.py`, `cogen.py`):** For ordinary unstaged Shen interpreters, `bta.py` infers `S`/`D` annotations (cross-checked by `stage.shen`), and `cogen.py` performs the direct syntax-directed translation (Holst, Birkedal & Welinder, Thiemann):
   - `S` expressions stay ordinary compile-time code.
   - `D` expressions become `scd/core/ir.py` constructors (`["add", ...]`, `["if", ...]`, `["while", ...]`, `["emit", ...]`).
   - Feeding an unstaged VM, query, decoder, or DSL interpreter into `scd cogen` **automatically emits** a standalone, Jones-optimal compiler (the exact equivalent of hand-staged `examples/vm/spec.shen`).
4. **Optional Literal Self-Application Control (`experiments/futamura/mix.shen`):** Because `bta.py` already emits two-level annotated syntax, a ~150-line offline `mix.shen` can optionally run literal `mix(mix, interp)` and `mix(mix, mix)` on small interpreters as an independent differential check against `cogen.py`—never as a production dependency.

### 3.5 Open Capability / Effect-Role Protocol (`scd/roles/protocol.py`)

Replace the hardcoded `EVENT_ROLES` / `EFFECT_ROLES` tuples in `tool/schema.py`, the `if role == ...` switches in `tool/sim/__init__.py`, `tool/host/`, and `LOCAL = {...}` in `tool/host/conform.py` with a single registration interface:

```python
class Capability(Protocol):
    name: str
    event_roles: dict[str, RoleSpec]    # role name -> required leading field shapes
    effect_roles: dict[str, RoleSpec]   # role name -> required leading field shapes

    def init_sim(self, world: SimWorld, config: dict) -> Any: ...
    def sim_effect(self, world: SimWorld, node: int, effect: tuple, draw: Draw) -> None: ...
    def sim_enabled(self, world: SimWorld) -> list[Action]: ...
    def sim_apply(self, world: SimWorld, action: Action, draw: Draw) -> TraceStep: ...

    def start_host(self, ctx: HostContext, config: dict) -> HostDriver: ...

    def check_causality(self, judge: ConformContext, segments: list[Segment]) -> None: ...
    def project_world(self, judge: ConformContext, segments: list[Segment]) -> list[WorldEvent]: ...
```

- **Built-in capabilities (`scd/roles/builtin/`):** `disk`, `net`, `timer`, `clock`, `output` are implemented using this exact protocol.
- **App capabilities (`scd/roles/app/`):**
  - `exchange_session`: models delayed, duplicated, out-of-order, and dropped fills/cancels/snapshots (from `example/trading-engine`).
  - `sql_tx`: models atomic local transaction commit/rollback + crash-before-or-after-commit (from `example/webapp`).
  - `http_server`: models request/response framing + dropped client replies (from `example/webapp`).
  - `packet_io` & `bgp_peer`: models Ethernet frame ingress/egress + BGP route updates (from `example/router-nlb`).
  - `remote_outbox`: models external provider effects with explicit `retention_ticks` expiry (from `experiments/outbox`).

### 3.6 Closed-Loop Production Debugging (`scd/verify/export_trace.py`)

In `tool/README.md`, section 5 notes: *"A failure found in a higher tier is a log, and a log is not a schedule: to keep it, write the history as a simulator trace or a mutant, where it replays."*

`scd judge --export-trace out.trace.json` closes that gap automatically:
1. `conform.py` already reconstructs the causally ordered interleaving of all nodes' `events.log` and `disk.log` segments (`boot`, `restart`, `deliver`, `local` steps).
2. `export_trace.py` serializes that reconstructed sequence directly into `FORMAT = "sim-trace/2"` (mapping each logged request to a scripted workload step, each crash/boot boundary to a `crash`/`restart` action, and each `cause` link to the corresponding delivery action).
3. `scd replay out.trace.json` replays the exact production failure locally in milliseconds against the WASM step, and `scd shrink out.trace.json` invokes Hegel/delta-shrinking to produce a minimal reproducer.

### 3.7 Unified CLI (`scd`)

| Command | Action |
|---|---|
| `scd check <manifest>` | Runs Shen-JIT refinement, deterministic sim, Hegel schedule falsification/shrinking, Maude bounded check (when configured), and mutant teeth. |
| `scd build <manifest> --target wasm\|native\|solo5\|static-lib -o <dir>` | Specializes spec + static config, emits binary/archive + `report.json` + ownership receipt. |
| `scd cogen <interp.shen> --division <S,D,...> -o <compiler>` | Runs offline BTA + direct `cogen` (2nd/3rd Futamura projection) to emit a standalone compiler for a domain interpreter. |
| `scd run <bundle>` | Runs the compiled WASM node with checksummed WAL (`events.log`, `disk.log`) and real capability drivers. |
| `scd judge <manifest> <node-dirs...> [--export-trace <file>]` | Validates causality, refinement, and invariants from WAL logs; optionally exports a failing run to `sim-trace/2`. |
| `scd replay <manifest> <trace.json>` | Deterministically replays a `sim-trace/2` trace against native, WASM, and `shen-jit`. |

---

## 4. Phased Execution Roadmap

### Phase 0: Package Scaffold & Shim (No Behavioral Change)
- **Deliverables:**
  - Create `scd/` package skeleton and move/re-export `tool/schema.py`, `tool/pe.py`, `tool/compile.py`, `tool/wasm.py`, `specializer/backend.py` cleanly.
  - Keep `tool/` as a backward-compatible facade so `python3 -m tool ...` and all `flake.nix` checks run untouched.
- **Verification Gate:** `nix flake check` passes 100% identically to `main`.

### Phase 1: Schema v2, Bounded Collections, ABI v2 & Diagnostics
- **Deliverables:**
  - Records, variants, bounded `bytes`/`str`, and bounded `map`/`queue`/`set` in `scd/core/schema.py` + `scd/core/pe.py` + Shen/Maude prelude.
  - Linear-memory binary ABI v2 in `scd/targets/abi.c.in` + `scd/targets/wasm.py` (with zero-import check retained).
  - Live scratch-bounds inference in `scd/core/ir.py` + `report.json` ownership receipt.
  - Port `accepted_job` to a `v2` variant using `map<key, job, 64>` alongside the existing v1 check.
- **Teeth (Must Fail):**
  - A WASM build that introduces a single host import (closes the open item in `WASM.md`!).
  - An out-of-bounds byte slice write or map capacity overflow traps cleanly with a non-zero failure code.
  - A seeded `memset` regression on the decoder benchmark fails the live-bounds check.
- **Verification Gate:** New flake check `scd-schema-v2` + all existing checks pass; decoder micro-benchmark drops from ~3.28 µs/row to <0.15 µs/row without hand-editing generated C.

### Phase 1.5: Modal Sequent Staging (`stage.shen`), Offline BTA & Direct `cogen` (`scd cogen`)
- **Deliverables:**
  - Implement `scd/core/stage.shen`: Davies–Pfenning modal `(code A)` `datatype` rules verified by `shen-jit` under `(tc +)`.
  - Implement `scd/core/bta.py` (binding-time analysis over `CoreAST` with `S`/`D`/`lift`/`memo` annotations) and `scd/core/cogen.py` (direct generating extension emitting standalone Shen/Python/WASM compilers targeting `scd/core/ir.py`, with automatic `let`-insertion/CSE).
  - Prove `scd cogen` on `experiments/ordinary_vm/interpreter.shen`: automatically generate a standalone, tagless VM compiler whose output matches hand-staged `examples/vm/spec.shen` and `tool/pe.py`.
- **Teeth (Must Fail):**
  - A stage-error mutant (branching on `(code boolean)` in a static `if`, or leaking a dynamic variable into stage 0) is rejected by `shen-jit` `(tc +)` under `stage.shen`.
  - A sharing/effect mutant (`square(effectful_read)`) must emit a single shared `let`-bound slot, not duplicate the dynamic expression.
  - Freeze `bta.py` and `cogen.py`, edit an opcode rule in `interpreter.shen`, re-run `scd cogen`, and verify the regenerated compiler produces the changed native behavior.
- **Verification Gate:** Differential check `cogen(interp)(prog) == pe(interp, prog) == shen_jit(interp, prog, input)` passes across VM, query, and pattern-matcher interpreters, with `(tc +)` green on all staged modules.

### Phase 2: Open Capability Protocol Refactor
- **Deliverables:**
  - Implement `scd/roles/protocol.py`.
  - Port `disk`, `net`, `timer`, `clock`, and `output` into `scd/roles/builtin/`.
  - Refactor `scd/verify/sim.py`, `scd/host/runtime.py`, and `scd/verify/conform.py` to dispatch strictly through registered `Capability` objects.
- **Teeth (Must Fail):**
  - A capability with a deliberately broken `check_causality` hook is caught by a synthetic causality-violation log.
  - Unregistered effect/event roles fail schema validation at build time.
- **Verification Gate:** `accepted_job`, `heartbeat`, `gossip`, and `solo5-cluster` (Raft) pass with byte-identical `sim-trace/2` digests.

### Phase 3: First Real-App Unification — `trading-engine` on Unified WASM Core
- **Deliverables:**
  - Implement `scd/roles/app/exchange_session.py` (sim fault model + real WebSocket/REST driver + WAL causality rules).
  - Port `example/trading-engine` core (`amounts`, `account`, `ledger`, `execution`, `strategy`, `invariants.shen`) onto Schema v2 (`record`, `variant`, bounded `map` for orders/balances) and compile to freestanding WASM.
  - Wire Hegel schedule falsification over exchange delays, duplicates, disconnects, and restarts.
- **Teeth (Must Fail):**
  - Re-introduce the historical pre-opening-statement adjustment bug ($100 reported balance vs. $101 journal) as a mutant; Hegel must discover and shrink it to a minimal `sim-trace/2` counterexample, and `conform.py` must reject it on real loopback logs.
- **Verification Gate:** New flake check `scd-trading-engine` passes across all rungs (Shen-JIT refinement, Hegel, WASM loopback WAL host, `conform.py`).

### Phase 4: Absorb `router-nlb`, `webapp`, and Static C Pattern Libraries
- **Deliverables:**
  - Implement `packet_io` + `bgp_peer` capabilities → port `example/router-nlb` (NAT ownership table as bounded `map`, lease deadlines via `timer`/`clock`).
  - Implement `http_server` + `sql_tx` capabilities → port `example/webapp` (Document Desk approvals + PostgreSQL outbox).
  - Implement `scd/targets/static_lib.py` (`.h` + `.c` + `lib*.a`) and route `experiments/patterns/` static library builds through it.
  - Retire `example/webapp/appc.py` from active product builds (archive as historical Cython baseline).
- **Verification Gate:** Full qualification (`example/qualify.py --full` equivalent) runs against the unified WASM/native packages for all three products; GoF C client tests pass against `static_lib.py` output.

### Phase 5: Closed-Loop Production Trace Export, Stdlib & Unified CLI
- **Deliverables:**
  - Implement `scd/verify/export_trace.py` (`scd judge --export-trace`) and verify that a mutant failure caught on loopback processes or NixOS VMs (`real-vm-mutant`) exports to a `sim-trace/2` file that replays deterministically in `scd replay` and shrinks via Hegel.
  - Extract the 5 reusable semantic modules into `scd/stdlib/` (`accepted_job`, `outbox`, `lease_ownership`, `double_entry_ledger`, `quorum_approval`), each with parameterized policy config, executable invariants, explicit environment assumptions, and witness suites.
  - Expose the unified `scd` CLI in `flake.nix` (`packages.<system>.scd`).
- **Verification Gate:** End-to-end closed-loop test: run a mutant node as a real OS process → `scd judge --export-trace` fails and writes `repro.trace.json` → `scd replay` reproduces the exact invariant failure locally in <50 ms.

---

## 5. Deprecation & Archival Map

To keep the repository clean while preserving historical research evidence:

| Existing Path | Fate After Unification |
|---|---|
| `tool/` | Evolves into `scd/` (kept as thin compatibility shim during Phases 0–4). |
| `specializer/backend.py` | Absorbed into `scd/core/ir.py` + `scd/targets/c11.py`. |
| `example/trading-engine`, `router-nlb`, `webapp` | Migrated onto `scd/` in Phases 3–4; `example/webapp/appc.py` archived as historical Cython baseline. |
| `experiments/patterns/` | Static C library emitter unified with `scd/targets/static_lib.py`; book catalogs retained as reference benchmarks/examples. |
| `experiments/unkernel_probe/` | Retained as Rung 5 research substrate; integrates with `scd run` once block+net+host-in-guest stabilizes. |
| `native/`, `logic/` | Retained under `archive/` (or clearly marked historical) as the original vertical-slice controls. |

---

## 6. Immediate Next Step

Start **Phase 0 + Phase 1** on a dedicated branch (`unify/phase-1-schema-v2`):
1. Scaffold `scd/` with zero-diff re-exports from `tool/` and verify `nix flake check`.
2. Design and test `scd/core/schema.py` v2 (`record`, `variant`, `bytes`, bounded `map`) + `scd/core/ir.py` live scratch bounds + ABI v2 zero-import WASM check.
