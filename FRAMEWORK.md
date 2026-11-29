# From Research Lab to General Framework

This document reviews the current `semantic-co-design` architecture, situates it against the classic software-engineering and programming-languages lineage (Gang of Four, Peter Norvig, Donald Knuth, Yoshihiko Futamura, and adjacent verification/systems traditions), and outlines a roadmap to unify the repository into a general, usable framework.

---

## 1. Current Architecture: Five Overlapping Stacks

The repository exhibits unusually rigorous engineering discipline—seeded negative controls ("teeth"), independent oracles, paired benchmarks, and explicit `UNKNOWN` verdicts. Structurally, however, it currently contains **five overlapping compiler and runtime stacks** that evolved to test different hypotheses:

| Stack | Key Files | Source Language | Target / Runtime | Strengths | Limitations |
|---|---|---|---|---|---|
| **1. `tool/`** | `tool/pe.py`, `tool/README.md`, `WASM.md` | Ordinary first-order Shen `(init, step)` | C11 & **import-free WASM** (`int64_t[]` ABI) | Full 5-rung verification ladder: deterministic sim, Hegel shrinking, Maude exhaustive search, WAL OS host, NixOS VMs, unkernel determinism. | Flat fixed-shape `int64` tuples, manual fixed-capacity slot tables (`tool/examples/accepted_job/spec.shen`), fixed set of 7 effect roles. |
| **2. `example/`** | `example/webapp/appc.py`, `example/LANGUAGE.md`, `example/README.md` | `app-shen/1` (rich values: strings, maps, JSON, bytes) | Cython / CPython ABI + Python hosts | Drives three real applications (Document Desk + PostgreSQL, Spot Trading Engine, Router/NLB + GoBGP) with reachable-state invariants. | Separate evaluator/compiler from `tool/`; coupled to CPython ABI; lacks `tool/`'s WASM isolation, Hegel schedule shrinking, and log-based conformance judge. |
| **3. `specializer/` + `examples/`** | `specializer/backend.py`, `specializer/FORMAT.md` | Explicitly staged Shen & Maude | Normalized JSON IR → C11 | Cleanest shared IR (`backend.py` is 154 lines); proves Shen and Maude lower to byte-identical C. | Author must manually stage the spec; fixed 65,536-word scratch banks. |
| **4. `experiments/patterns/`** | `experiments/patterns/README.md`, `experiments/patterns/projections/README.md` | JSON profiles & integer AST (Shen/Maude) | C11 static libs (GoF) & Python codegen (SICP/PAIP) | Demonstrates that 75 classic patterns decompose cleanly into static build-time configuration vs. dynamic runtime input. | Ad-hoc per-pattern generators; `projections/core.shen` is a separate minimal specializer. |
| **5. `native/` + `logic/`** | `GOAL.md`, `native/spec.py`, `logic/build.py` | JSON FSMs / 2-digest Shen & Maude | C + SQLite binaries | Early vertical slices that established the thesis. | Superseded by `tool/` and `example/`. |

### The Core Structural Tension

Two halves of a compelling framework currently live in separate directories:

- **`tool/`** holds the **breakthrough verification and execution architecture**: import-free WASM + algebraic effect roles + deterministic simulation + Hegel shrinking + Maude exhaustive search + post-hoc WAL conformance judging.
- **`example/`** holds the **real-world application ergonomics**: records, strings, maps, bytes, and real PostgreSQL/HTTP/BGP/exchange drivers.

Unifying these two halves is the single highest-leverage step toward a general framework.

---

## 2. Comparison to the Classic CS Lineage

### Gang of Four (*Design Patterns*)
- **What GoF actually is:** Runtime mechanisms for deferring binding time in statically typed OO languages (virtual dispatch, Strategy, Visitor, Decorator, Chain of Responsibility, State).
- **What this repo proves:** In `experiments/patterns/gof/README.md`, when a pattern's configuration is fixed for a release, partial evaluation *dissolves* the pattern's runtime structure (successor links, object graphs, vtables, reflective lookups) while preserving its behavioral contract.
- **What GoF still teaches:** GoF is not only about indirection—it is about **open boundaries**. Partial evaluation should collapse *internal* policy, routing, and state-machine indirection, while keeping **Bridge / Strategy / Adapter** boundaries *open* at the host/driver layer so users can swap PostgreSQL, SQLite, HTTP, or simulated transports without modifying the compiler.

### Peter Norvig (*PAIP* & "Design Patterns in Dynamic Languages")
- **Norvig's thesis:** In *PAIP* (`experiments/patterns/paip/README.md`), Norvig's signature technique is **data-driven programming + rule compilation**: represent rules, grammars, or Horn clauses as data, interpret them while developing, and compile them into host-language functions (e.g., Ch. 6 tools, Ch. 12 compiling Prolog, Ch. 23 compiling Scheme).
- **Where this repo goes beyond Norvig:** Norvig compiles a spec to *one* artifact (fast Lisp code). This repo specializes *one* spec into **multiple semantically linked artifacts**: a native/WASM step function, a deterministic simulator, a Maude model, a prefix monitor, and a production log conformance judge—checked against an *independent* contract.
- **What to borrow from Norvig:** **Ergonomics and layered combinators.** Norvig's programs are short and readable because he builds composable domain tools (pattern matching, unification, search, memoization) on top of expressive data. A usable framework needs Norvig-style high-level combinators that compile down to `tool/`'s deterministic core rather than forcing authors to hand-code fixed-capacity slot arrays.

### Donald Knuth (*TAOCP*, Literate Programming, TeX/`TRIP`)
Three Knuthian lessons follow directly from the repo's own evidence:
1. **Empirical performance honesty ("the critical 3%"):** Measurements in `benchmarks/README.md` and `experiments/patterns/README.md` show:
   - In the trading engine, the specialized transition accounts for only **4.9–7.7%** of durable-call time (at most 1.08× speedup even if reduced to 0 ns).
   - In the streaming decoder, a single unconditional `memset` of a 512 KiB scratch bank caused a **42× slowdown** (`3.276 µs` → `0.078 µs` once fixed).
   - **Implication:** Position the framework not as "faster than handwritten C," but as **correct-by-construction, replayable, multi-artifact software** where specialization eliminates interpretation overhead and makes simulation/exploration fast.
2. **Data structures and memory layout (*TAOCP* Vol. 1 & 3):** `tool/`'s primary scaling wall is representational: linear scans over fixed-size Shen lists (`capacity: 2`) and fixed 65,536-word scratch banks. A real framework needs **generated, bounded, specialized data structures** (static-capacity open-addressed hash tables, ring buffers, arenas) whose layout is derived from the schema rather than hand-coded as Shen cons-list recursion.
3. **Torture tests as first-class artifacts (TeX's `TRIP` test):** The repo's "teeth" (seeded mutants that must be caught by refinement and invariants) and retained witnesses are an executable descendant of Knuth's `TRIP` test and should remain a signature feature.

### Yoshihiko Futamura (The Three Projections) & Modern Partial Evaluation
- **Current position on the Futamura ladder:**
  - **1st Projection** (`mix(interp, prog) = target`): Proven thoroughly across `specializer/`, `tool/pe.py`, `example/webapp/appc.py`, and `experiments/patterns/projections/`.
  - **2nd & 3rd Projections** (`compiler` and `cogen` via self-application): Rightly deferred in `RESEARCH.md`. As Neil Jones (*Partial Evaluation and Automatic Program Generation*) and Tiark Rompf (LMS / *Staged Abstract Interpreters*) demonstrated, self-applying an online partial evaluator is fragile and hard to debug; a clean, binding-time-aware specializer (like `tool/pe.py`) is far more predictable and maintainable in practice.
- **The deeper Futamura insight:** The real breakthrough here is **Non-Standard Interpretation + Specialization** (in the lineage of Wei, Chen & Rompf's *Staged Abstract Interpreters*): specializing *one* semantics across **multiple interpretations** (production WASM, deterministic simulator, Maude model checker, trace monitor).

### Adjacent Systems & Verification Lineages
- **Abadi & Lamport (TLA+ / Refinement Mappings):** TLA+ suffers from the *spec-to-code gap*—teams model-check TLA+, then hand-write Go/Rust and hope it refines the spec. `tool/` closes that gap: the spec *is* the compiled WASM binary, and `conform.py` checks real OS logs for refinement against the spec.
- **Plotkin & Pretnar (Algebraic Effects & Handlers):** `(State, Event) -> [State', Effects]` plus manifest-declared **roles** (`disk-write`, `send`, `timer-set`, `output`) is an algebraic effect system with swappable handlers (Simulator, Maude, OS WAL Host, Unkernel).
- **FoundationDB / TigerBeetle / Antithesis (Deterministic Simulation Testing):** Rather than retrofitting determinism onto a sprawling C++/Linux codebase, `tool/` achieves determinism **by construction** via import-free WASM, reserving `unkernel` for whole-OS determinism where needed.

---

## 3. Roadmap: Building a General, Useful Framework

The central architectural decision is:

> **Make `tool/`'s architecture the single core—Pure Deterministic Core + Algebraic Effect Roles + Multi-Rung Verification—and upgrade its value model, data structures, and driver ABI so it can host all three `example/` applications.**

### Pillar 1: Unify on One Core IR, One Specializer, and One WASM ABI
- **Consolidate compilers:** Evolve `tool/pe.py` (online PE with `Split` joins, CSE, binding-time divisions, widening) + `specializer/backend.py` (normalized IR → C11 / freestanding WASM) as the single compilation pipeline.
- **Upgrade the ABI beyond `int64_t[]`:** Preserve the **zero-import freestanding WASM** guarantee while replacing the raw `int64_t` vector with a **schema-generated linear-memory binary codec** supporting signed 64-bit ints, fixed-point decimals, byte slices/strings, tagged variants, and records.

### Pillar 2: Solve the Knuth Problem — Schema-Generated Data Structures & Diagnostics
- **Bounded collections in the schema:** Add `map<K, V, max_entries>`, `queue<T, max_entries>`, and `set<K, max_entries>` to the manifest schema. Lower them to fixed-capacity open-addressed hash tables and ring buffers in C/WASM while preserving pure functional semantics in Shen/Maude.
- **Live scratch-bounds inference:** Infer exact live scratch bounds in `backend.py` to eliminate unnecessary full-bank zeroing.
- **Binding-time diagnostics:** Emit a specialization report on every build showing which static parameters folded, which loops specialized vs. widened, and any surviving dynamic dispatch or budget-hit warnings.

### Pillar 3: Extensible Capability / Effect-Role Protocol (The GoF Boundary)
Generalize `tool/`'s 7 hardcoded roles into an open **Capability Contract**. Any new capability (e.g., `postgres-tx`, `http-server`, `raw-socket`, `exchange-ws`, `remote-outbox`) declares:
1. **Typed Effect & Event schemas** (what the WASM step emits and receives).
2. **Real Host Driver** (thin, audited OS/network/DB adapter; business logic stays strictly in the specification).
3. **Simulator Fault Model** (what can fail, delay, reorder, duplicate, or expire in `sim/` and Hegel).
4. **Conformance Law** (the causality and durability rules `conform.py` checks on WAL logs).

### Pillar 4: Norvig-Style Standard Library of Verified Semantic Modules
Ship reusable, parameterized semantic modules—each with executable laws, rival policies, and explicit environment assumptions:
- **`AcceptedJob` / Idempotent Command** (configurable cancellation policy and key lifetime)
- **`TransactionalOutbox`** (explicit local-atomic vs. remote-deduplicated retention assumptions)
- **`LeaseOwnership`** (active/standby failover with explicit lease bounds, from `router-nlb`)
- **`DoubleEntryLedger`** (balance/reservation/journal conservation invariants, from `trading-engine`)
- **`QuorumApproval`** (monotonic threshold and precedence laws, from `webapp`)

### Pillar 5: Productize the Developer Loop ("Conformance as a Product")
Package the framework around four CLI commands closing the loop between production and simulation:
1. **`scd check`**: Shen reference refinement, deterministic simulation, Hegel schedule falsification/shrinking, Maude bounded exhaustive search, and mutant "teeth" checks.
2. **`scd build`**: Specialize spec + static config/policy into import-free WASM (or C library) plus a signed ownership receipt (source, compiler, schema, and driver digests).
3. **`scd run`**: Run the WASM module inside the checksummed-WAL host with real capability drivers.
4. **`scd judge <logs>`**: Validate production/staging logs for causality, refinement, and invariants, and **export any failing production log into a minimal, deterministic simulator trace** for local replay.
