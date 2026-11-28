# tool: one Shen specification, compiled, simulated and explored

A developer writes the behavior of a node as ordinary Shen. This package

1. specializes that Shen to a native step function ([compile.py](compile.py), [pe.py](pe.py)),
2. runs the same native code under a deterministic simulator that owns the clock, the network, the disks, crashes and the schedule ([sim/](sim/)),
3. checks every simulated step against the Shen source in shen-jit and evaluates invariants written in Shen over the traces ([check.py](check.py)),
4. translates the same Shen source to Maude and searches the same environment exhaustively within a bound ([maude.py](maude.py)),
5. lets Hegel generate the simulator's schedules, faults and workload and shrink a failing one ([sim/hegel.py](sim/hegel.py)),
6. runs the same code, built as an import-free WebAssembly module ([wasm.py](wasm.py)), as real OS processes with real sockets, files and clock, and checks what the processes logged against the same Shen source and the same invariants ([host/](host/)),
7. packages the node with its host as a NixOS service, with a test that runs it on virtual machines, where the process kill, the power loss, the partition and the packet loss are real ones ([../nix/vm.nix](../nix/vm.nix)). That test is written and evaluated and has not been run: see section 9.

```sh
nix develop -c python3 -m tool check kernel         # the compiler's and the translator's own checks
nix develop -c python3 -m tool check sim            # the simulator's own checks
nix develop -c python3 -m tool check accepted_job   # the first application
nix develop -c python3 -m tool check gossip         # three nodes: send, timers, partitions
nix develop -c python3 -m tool compile accepted_job /tmp/out   # IR, C, library, executable
nix develop -c python3 -m tool real accepted_job    # the same application as killed and restarted processes
nix build .#checks.x86_64-linux.real-vm -L          # the same application on NixOS machines (Linux with KVM)
```

Applications kept outside the kernel are run the same way: `tool check workflow` and `tool check raft` ([targets/](../targets/)), and `tool check solo5-host` and `tool check solo5` for the effect shim, with `tool check solo5-cluster-host` and `tool check solo5-cluster` for three Raft servers on it ([solo5/](solo5/README.md)).

`nix flake check` runs the kernel, simulator and gossip checks as `checks.<system>.sim-tool`, and `hegel-step`, `workflow`, `raft`, `raft-mutants`, `solo5-host` and `solo5-cluster-host` as gates of their own. `tool check solo5` and `tool check solo5-cluster` need Linux, or a Linux container.

[../WASM.md](../WASM.md) lists these as rungs of one ladder and says, for each, what was run, with what result, and what was not.

## 1. Specification convention

A node is one pure Shen function and one initial value.

```shen
(define <init>  NodeId NodeCount -> State)
(define <step>  State Event -> [State' Effects])
```

* **State** is a list of fixed shape whose leaves are numbers, symbols or booleans. The shape never changes at run time. A bounded collection is a list with a declared number of slots; the specification keeps its own occupancy marks (a status symbol or a count) inside the slots.
* **Event** is a tagged list `[tag field ...]`. Everything nondeterministic reaches the node only as an event: a client request, a message arrival, the acknowledgement of a disk write, the result of a disk read, a timer, a clock reading, a restart.
* **Effects** is a list of tagged lists `[tag field ...]`, at most `max_effects` long. Every external action leaves the node only as an effect: send, reply, disk write, disk read, set or cancel a timer, read the clock.
* **Durable state** is what the node asked the disk to write and the disk has made durable. An acknowledgement event tells the node a write is durable; before that event the node may not rely on it. Memory is lost at a crash: the simulator replaces the state with `<init>` (computed by `node_init` in the native library) and delivers the `restart` event, and the specification says there what it reads back.
* **What a specification may assume of its environment** is listed under [Environment rules](#environment-rules). Everything else, including which acknowledgement belongs to which write, is the specification's business.
* The specification is ordinary Shen that computes values. It never mentions residual code, the simulator, or integers standing for symbols. `shen-jit` runs the same file unchanged, and that run is the reference for the native code.

The step must be total on every state and event the system can reach. A Shen error (no clause matches, `simple-error`, division by zero, integer overflow) is a *trap*: the native step returns an error code, the simulator records the failing action as a final step of kind `error`, and the run ends `error: ...`.

### The manifest

`node.json` sits next to the specification. The compiler and the simulator both read it, so the integer meaning of a symbol, an event or a state field is declared once.

```json
{
  "name": "accepted_job",
  "spec": "spec.shen", "step": "job.step", "init": "job.init",
  "symbols": ["unknown", "free", "stored", "idle", "writing", "ok", "conflict", "full"],
  "state": [{"capacity": 2, "of": ["sym", "num", "num"]},
            ["sym", "num", "num", "num", "num", "num"],
            "num"],
  "events":  {"submit":  {"role": "request",    "fields": ["num", "num", "num"]},
              "written": {"role": "disk-ack",   "fields": ["num"]}},
  "effects": {"write":   {"role": "disk-write", "fields": ["num", "num", "num", "num"]},
              "reply":   {"role": "output",     "fields": ["num", "sym", "num"]}},
  "max_effects": 2,
  "invariants": {"file": "invariants.shen", "state": ["inv.a"], "trace": ["inv.b"]}
}
```

A shape is `"num"`, `"sym"`, `"bool"`, a list of shapes, or `{"capacity": n, "of": shape}` for `n` slots. `symbols` lists every symbol that can be a runtime value; event and effect tags are appended automatically. Symbol codes are the 1-based positions in that table, so zero padding is never a symbol.

### Roles

The simulator knows nothing about an application. It acts on the *role* of each effect and produces events by role. The leading fields of an effect or event with a role are fixed; anything after them is the application's.

| Effect role | Fields | What the simulator does |
|---|---|---|
| `output` | any | A message to the outside world. It may be delayed, dropped or duplicated before the client sees it. |
| `send` (`"deliver": tag`) | `Dest`, payload | Queues the `recv` event `[tag Src payload]` for node `Dest`. May be delayed, dropped, duplicated, reordered or cut by a partition. |
| `disk-write` | `Token`, `Key`, value | Appends to the node's pending writes. A later *sync* makes the row durable and queues `[ack Token]`. |
| `disk-read` | `Token`, `Key` | Queues `[result Token Key Found value]` from the durable rows (`Found` is 1 or 0; a missing row reads as zeros). Pending writes are not visible to reads. |
| `timer-set` | `Id`, `Delay` | Replaces any pending timer `Id` and queues `[timer Id]` at clock + `Delay`. |
| `timer-cancel` | `Id` | Removes pending timer `Id`. |
| `clock-read` | `Token` | Queues `[clock Token Now]`. |

| Event role | Fields | Source |
|---|---|---|
| `request` | any | The workload. |
| `recv` | `Src`, payload | A `send` effect. |
| `disk-ack` | `Token` | A synced write. Dropped if the node crashed first. |
| `disk-read-result` | `Token`, `Key`, `Found`, value | A `disk-read` effect. |
| `timer` | `Id` | A `timer-set` effect. |
| `clock` | `Token`, `Now` | A `clock-read` effect. |
| `restart` | none | Delivered first after boot and after every crash. |

## 2. Compiler

`pe.py` is the partial evaluator that was `experiments/branching_vm/pe.py`, generalized. That file is now a short front for it and `experiments/branching_vm/check.py` passes unchanged against it. What it gained:

* **Clause selection on runtime data.** A literal pattern, a repeated pattern variable or `=` that meets a runtime leaf becomes a residual test, and the clauses of the function become residual branches in source order. A `where` guard is evaluated only when its patterns match. When no clause is left the residual code traps, as Shen raises.
* **Typed leaves and one symbol table.** A runtime leaf is a number, a symbol or a boolean. A symbol is compared by its code from the manifest table; a number never equals a symbol. A symbol that meets runtime data and is not in the table is a compile error. A residual block is named by its function and its static arguments with their types, so a loop entered with `true` and one entered with `1` are two blocks.
* **Joins instead of duplication.** A runtime conditional in value position evaluates both arms and joins them leaf by leaf into temporaries. Where the two arms have different shapes (two effect lists of different length) the join keeps a `Split`, resolved only where something inspects it or at the return, by re-testing the condition.
* **Sharing.** Residual expressions are hash-consed per control-flow scope and counted. A node used more than once is bound to a slot where it was created.
* **Binding times at specialization points.** A specialization point is a tail call under runtime control that re-enters a function already being unfolded. The default division is the old one (an argument holding runtime data has its numbers lifted, a fully static argument stays static). Two controls replace it where it is wrong: `division={"f": ["S", "D", None]}` fixes the binding time of an argument at the entry, and `widen=k` turns a static number into a runtime value once it has taken more than `k` distinct values at one position of one argument shape.
* **Event dispatch.** The entry of a compiled step tests the runtime event tag against each declared event kind and specializes the step once per kind with that tag static, so the specification can pattern match on events of different arity.

### Native ABI

```c
int64_t node_init(int64_t node, int64_t nodes, int64_t *out, int64_t capacity);
int64_t node_step(const int64_t *in, int64_t count, int64_t *out, int64_t capacity);
```

| Vector | Layout |
|---|---|
| `node_init` `out` | the state leaves of `(<init> node nodes)` in depth-first order |
| `node_step` `in` | state leaves in depth-first order, event tag code, event fields, zero padding to `state + 1 + widest event` |
| `node_step` `out` | new state leaves, effect count `n`, then for each effect its tag code and its fields |

Both return the number of integers written, or `-1` when the specification has no result (a trap), `-2` for a read outside the input, `-3` when `capacity` is too small, `-4` when an input integer is outside `[-2^61, 2^61 - 1]`. `capacity` never needs to exceed `state + 1 + max_effects * (1 + widest effect)`. The functions keep nothing between calls, so any number of node instances share one library.

`<init>` is specialized with the node number and the node count as runtime integers, so the initial state, which is also a node's memory after every crash, is in the library and not computed beside it. The simulator calls `node_init`; `check.refinement` compares it with shen-jit for every node.

`tool.compile.build` writes `node.ir.json`, `node.init.ir.json`, `node.c`, the shared library and `node`, an executable: `node init <node> <nodes>` prints the initial state, and with no arguments it speaks the line protocol of `specializer/driver.c.in` (one vector per line; a failure prints `trap <code>`). The library is loaded through a copy named by its contents (`node.<hash>.dylib`), because the loader caches an image by path and would hand back stale code for a library rebuilt in place.

### Arithmetic

Native arithmetic has the meaning shen-jit gives it, traps included:

* Integers are exact in `[-2^61, 2^61 - 1]`. `+ - *` whose result leaves that range are a Shen error ("integer overflow") and a native trap; nothing wraps. An operation that can trap is evaluated where the specification evaluates it, even when its value is never used. The generated C has no signed overflow and no unchecked division: the kernel check runs the edge rows through a `-fsanitize=signed-integer-overflow,integer-divide-by-zero` build.
* `(shen.mod A B)` follows the kernel's definition: `A` when `B > A` (so `(shen.mod -7 3)` is `-7`); otherwise `B` must be positive and the first `B * 2^k` above `A` must be exact, and the result is the remainder; otherwise there is no answer and the native step traps. Where shen-jit does not terminate (`B = 0`, `A >= 0`) the native step traps too; that one case cannot be compared.
* Division is accepted only as `(/ (- A (shen.mod A B)) B)` and follows from the above: `0` when `B > A` and `B` is not zero, the floor quotient when `0 < B <= A`, a trap otherwise.
* A literal outside `(-2^61, 2^61)` or written as anything but a plain integer (`1.5`, `1e2`) is refused at compile time: shen-jit reads those as floats or as exact integers in exponent notation, and the compiler does neither.

### Compiler limits

* **Values.** Runtime leaves are integers in `[-2^61, 2^61 - 1]`, declared symbols and booleans. No strings (except as the argument of `simple-error`), floats, vectors, tuples, closures or higher-order calls, no `<-` clauses, and type signatures are skipped, not checked. Supported forms: `define` with literal, variable, wildcard, list and repeated-variable patterns, `where`, `if`, `cases`, `let`, `and`, `or`, `not`, `=`, `+ - *`, `< > <= >=`, `shen.mod`, `simple-error`, and the system functions `append length element? reverse nth hd tl cons cons? empty?` (written in Shen in `pe.py` and specialized like user code).
* **Fixed shapes.** The state returned by a step must have the manifest's shape on every path. A list whose length depends on a runtime number cannot be built. Access to a bounded collection by a runtime index is a chain of tests, linear in the capacity at every access site, so capacities belong in the tens. `<init>` is compiled with a runtime node number and node count, so it cannot recurse on either outside tail position.
* **Recursion.** Recursion bounded by static structure is unfolded. Recursion controlled only by runtime data must be in tail position (it becomes a residual loop). Anything else is refused with "unfolding too deep": recursion on a runtime value outside tail position, static recursion more than a few thousand calls deep, and a loop that never ends, even on a path no run takes, because a call with no runtime test before it is unfolded. There are no residual calls. A function of more than about 2,000 clauses is refused because the residual conditional nests too deeply to lower.
* **Splits multiply.** `k` independent runtime decisions about whether an effect is present give up to `2^k` output paths. A specification that needs many optional effects per step should say so with one conditional that picks among whole effect lists.
* **Tail-position decisions never join.** A runtime `if` or clause choice in tail position continues separately on each arm. `k` such decisions in a row, each followed by a tail call to a function not already being unfolded, give about `2^k` copies of the rest of the program and as many slots, since slots are not reused across arms (measured: 8 stages 4,605 IR nodes and 256 slots, 12 stages 73,725 and 4,096, 16 stages 1,179,645 and 65,536, against 351 nodes and 33 slots for the same 16 decisions as a `let` chain). The same decisions written as `let` bindings in value position join and stay linear.
* **Slots.** Every arithmetic operation takes a slot of its own, because it must be evaluated where it stands. The slot array is zeroed on every step.
* **Widening** covers numbers at fixed argument shapes. A list that grows without bound under runtime control still exhausts the block budget.
* **Traps** are compared with Shen errors as "no result"; error messages are not compared. A symbol used where a number is needed is a compile error, not a residual trap. A static computation that Shen would answer with an error (a constant expression that overflows, for example) is a trap on that path.
* **Evidence is differential.** Nothing here proves that specialization preserves meaning. The kernel check compares the rows listed in [section 6](#6-what-the-retained-checks-establish) and a fixed set of seeded random programs; each application compares the pairs its simulation and its bounded searches reach. An operator or a form that no retained row uses is untested.

## 3. Simulator

`tool.sim` is seeded, single-threaded, reads no clock and performs no I/O. One `World` holds a virtual clock, the node states (integer vectors, stepped through the ABI of one shared library, initialized by `node_init`), a keyed disk and a queue of pending writes per node, queued network events, queued local events, outputs in flight, fault budgets and the workload state.

`World.enabled()` lists every action that may happen next and `World.apply(action, draw)` performs one. All nondeterminism is the choice of action plus the integers drawn inside it.

| Action | Meaning |
|---|---|
| `deliver node event`, `local node event` | The node handles a network or a local event. With crash budget left, a draw decides whether it dies after some proper prefix of its effects. A network event for a down node is lost. |
| `sync node` | The oldest pending write becomes durable and its acknowledgement is queued. |
| `output payload` | An output reaches the outside world. |
| `drop`, `dup` | Lose or duplicate one network event or output (budgeted). Neither takes virtual time. |
| `crash node` | Memory and queued local events are lost. A draw picks how many of the oldest pending writes reach the disk anyway; the rest are gone and no acknowledgement is ever delivered. |
| `restart node` | The state becomes `<init>` and the node handles `restart`. |
| `partition mask`, `heal` | Timed schedules only: sends across the cut are discarded. |
| `oneway node in`, `oneway node out` | Timed schedules only, with `budget["oneway"]`: an asymmetric cut. Everything sent to the node (`in`) or by it (`out`) is discarded until `heal`; the other direction still works. |
| `client ...` | The workload acts, for example by injecting a request. |

Two ways to schedule:

* `sim.run(native, workload, profile, seed)` is the timed, seeded schedule. Delays are drawn for every message and disk operation, the earliest due item runs next, and faults, restarts and client actions are interleaved by seeded coin flips within the profile's budgets. Reordering comes from the delays. The run ends `quiescent` (nothing queued, no client or restart move left), `max_steps`, or `error: ...` when the specification failed.
* `sim.explore(native, workload, profile)` visits every reachable state of an untimed profile (no delays, clock fixed at 0, any enabled action next) and returns the set of reachable observations and facts about the search, among them every `(state, event)` the native step was run on. It raises rather than truncate when `max_states` is exceeded.

`sim.script(native, workload, profile, actions)` runs an arbitrary list of actions and draws, which is how traces are shrunk; its trace has no seed and ends `quiescent`, `open` or `error: ...`.

`sim.replay(native, workload, trace)` raises `Divergence` unless the trace is exactly what its contents claim. The steps are re-executed from their recorded actions and draws alone and every record must reappear, a final `error` step included. A scripted trace is then compared whole, with its end recomputed. A seeded trace is also run again from its seed and profile and compared byte for byte, which is what vouches for the seed, the rates, the step bound and the end: a cut-off prefix of a schedule is itself a valid script, so the steps alone cannot.

### Environment rules

These are the properties of the environment that a specification may rely on, and therefore the properties every real effect shim (for example on Solo5) has to provide for a checked guarantee to carry over. They are implemented in `World` as one small method each, and `tool check sim` shows for each that a simulator breaking it is told apart from the real one.

* A disk row is written whole or not at all, syncs happen in the order the writes were issued, and a crash keeps a prefix of the pending writes.
* **No completion crosses a crash.** An acknowledgement, a read result, a timer or a clock reading queued for a node is discarded when the node dies. AcceptedJob's safety depends on this rule and its check demonstrates the dependence.
* A node that dies during a step performed exactly the effects before the point of death, in order, and none after.
* A read sees durable rows only.

### Trace format (`sim-trace/2`)

`sim.dumps(trace)` is the canonical encoding (sorted keys, no whitespace); `sim.digest` is its SHA-256.

```json
{"format": "sim-trace/2", "schema": "accepted_job", "seed": 0, "profile": {...}, "end": "quiescent",
 "steps": [{"i": 4, "t": 16, "kind": "deliver", "action": ["deliver", 0, ["submit", 0, 8, 11]],
            "draws": [0, 2], "node": 0, "event": ["submit", 0, 8, 11],
            "pre": [...], "post": [...], "effects": [["write", 0, 0, 8, 11]], "applied": 1,
            "world": {"up": [true], "states": [[...]], "disks": [[]],
                      "pending": [[[0, 8, 11]]], "outputs": []}}]}
```

Every step has `i`, `t` (virtual time), `kind`, `action`, `draws` and the `world` after it: `states` holds `null` for a down node, a disk is its rows `[key, value...]`, `pending` is the writes not yet synced, per node and oldest first, and `outputs` is the outputs still in flight. A step in which a node ran also has `pre`, `post`, all `effects` and `applied`, the number that took effect. When the node died in the step, `before_crash` is the world as the applied effects left it, and `crashed`, `persisted` and `lost_writes` describe the crash. `kind` is one of `boot restart deliver local lost sync output drop dup crash partition oneway heal client error`; an `error` step is the last one, carries the failing action and the message, and its `world` is the world at the failure.

### Simulator limits

* One step function per world. Nodes differ only by state.
* The disk is a keyed row store with in-order sync. There is no corruption, no torn row, no full disk and no failed read.
* A `sync` is an action of its own, so no write becomes durable between two effects of one step, and a step that writes a row and then reads it always reads the old row. A device whose writes are synchronous would hand back the new one. Simulation is therefore not a superset of such a device for that one pattern; the Solo5 shim refuses the read for this reason ([solo5/README.md](solo5/README.md#a-read-of-a-row-the-same-step-wrote)). Lifting the limit means a draw inside `World.step` and a matching nondeterministic choice in the Maude environment's `app`.
* Local events (acknowledgements, read results, timers, clock readings) are never dropped, duplicated or delayed past a crash. There is no profile in which a stale completion arrives, so a specification's own defence against one could not be tested here. A partition discards at send time; messages already in flight still arrive.
* There is no source of randomness for a node. A specification that needs a random number needs a new effect role for it (see extension points).
* The seeded schedule is one random policy. What it covers is whatever the seeds reach; the checks report how many seeds show each required history.
* `check.effects_applied` audits disk writes and outputs against the snapshots. Sends and timers are not in the snapshot and are not audited; the cut itself is the same code path for every role.
* Trace bytes depend on the pinned Python's `random` module.

## 4. Checkers

`tool.check` holds the application-independent parts.

* **`refinement(schema, native, pairs, nodes=1)`**: every `(state, event)` in `pairs` is evaluated by the same Shen file in one shen-jit process and compared with the native result, and `node_init` is compared with `<init>` for every node. `step_pairs(traces)` collects the pairs a simulation reached, and `sim.explore` returns the ones a bounded search executed.
* **`invariants(schema, traces)`**: invariants are Shen functions in the file the manifest names. A state invariant takes a world `[Up States Disks]`; a trace invariant takes the whole list of steps `[Kind Node Event Effects World]`, where `Effects` are the effects that took effect and `World` is the world they left. A step in which the node died is two steps there, the second of kind `crash`, so an effect is never judged against a disk that only the crash produced. Each invariant holds when it returns `true`; anything else is reported. `predicates` evaluates witness predicates the same way.
* **`effects_applied(schema, traces)`**: in every step the disk queue and the outputs in flight grew by exactly the disk writes and outputs recorded as applied, read from the snapshots before any crash. It returns how many effects were visible in each step a node died in.
* **`maude_refinement(modules, schema, pairs)`** and **`maude_agreement(...)`**: see below.
* **`shrink(native, workload, trace, still_fails)`**: removes one step at a time while the failure remains, giving a 1-minimal replayable trace.

### What is and is not checked between Shen and Maude

`maude.step_module` translates the Shen source text clause by clause into an equational module: one operator per function, one per clause, with an `owise` equation from each clause to the next for a pattern that does not match, a three-way guard operator for `where` (true takes the clause, false goes on, an error stays an error), and `let` as an auxiliary operator. A Shen error is a term with no normal form of sort `Val`, and every operator is strict in it. Arithmetic has shen-jit's range and `shen.mod` the kernel's definition. `maude.environment_module` instantiates a fixed Maude model of the untimed environment with the manifest's roles and the example's workload rules; `search` from the initial world to `done(O)` returns the reachable observations.

Checked:

1. The translator itself, in `tool check kernel`: 762 calls of [kernel/translate.shen](kernel/translate.shen) (wildcards beside a variable named `W1`, repeated variables, guards that are false or errors, strict `=`, unused bindings, every operator to the edge of the integer range) reduce to what shen-jit returns.
2. The translated step reduces every `(state, event)` pair reached in simulation and in the bounded searches to the result of the native step, which the refinement check ties to shen-jit.
3. On a few small bounds per example, Maude's reachable observation set equals the one `sim.explore` computes by running the native step, and no reachable delivery is stuck (a trap). The bounds include crash, drop and duplicate budgets; `tool check sim` adds a node with several effects per step and several writes pending.
4. Teeth: for a mutated specification, Maude on the mutant and the simulator on the original must differ, and the translation of a mutant must not pass the step check against the unedited native code. For the environment: five broken simulators and three edited Maude models must each differ from the other side.

Not checked:

* The translator is not proved. Agreement is known only on the calls and pairs tested.
* The Maude environment and `tool/sim` are two hand-written models of one design by one author. Their agreement is the observation-set equality at the bounds and nothing more: not timed behavior, not partitions, not larger bounds, not liveness.
* Observations are sets: how many times an output was delivered is not observed, in either model.
* The Shen invariants are evaluated on simulator traces. Over the Maude observation set the safety and witness conditions are Python predicates in the example's `check.py`, restated by hand.
* An inexact `(/ A B)` is a float in Shen and stuck in Maude; the compiler refuses such a program, so the difference cannot reach a compared pair.

## 5. Extension points

A new application is a directory `tool/examples/<name>/` with `node.json`, `spec.shen`, `invariants.shen`, `workload.py` and `check.py`. `python3 -m tool check <name>` imports `tool.examples.<name>.check` and calls `main()`; add the name to the `sim-tool` line in `flake.nix`. A larger application can live in `targets/<name>/` with the same files instead: `check`, `record` and `compile` look there when `tool/examples/<name>` does not exist.

* **Workload** (`tool.sim.Workload`): `initial(profile)` returns plain immutable data kept in `world.client`; `actions(world)` lists what the outside may do; `apply(world, action, draw)` injects requests with `world.request(node, event, draw)` and *replaces* `world.client`. A workload that reacts to what a node says (a worker, a peer service) defines `deliver(world, payload, draw)`: it is called for every delivery of an output, a duplicate as well, may do what `apply` may, and what it returns is added to the record of the `output` step. Its Maude counterpart is `workload["output"]`, rules for `{ out(V) ... }` that replace the one that only records the delivery (`targets/workflow/workload.py` has both). For the bounded search the same workload is given as Maude rules over `{ ... R }` (see `examples/*/workload.py`). Give the workload enough variety to distinguish the specification's cases: with one key, a key comparison is unconstrained.
* **Profile** (`sim.profile(...)`): `nodes`, `timed`, `budget` (`crash`, `drop`, `dup`, `partition`), `max_steps`, rates and delay ranges for the seeded schedule, `observe_states` to put node states into observations. Optional keys, absent by default so that existing traces keep their bytes: `budget["oneway"]` (asymmetric cuts); `delay["timer"] = [low, high]`, a percentage drawn for every timer that is set, and `timer_rate = [percent per node]`, a clock that runs slow or fast, so that a timer set for `d` fires after `d * rate / 100 * skew / 100`; `budget["timer"]`, the number of timer events that may be delivered, which is what makes an untimed search finite for a node that re-arms its timers (the Maude environment has the same budget); `slow = {"net": percent, "disk": percent}` with `delay["net-slow"]` and `delay["disk-slow"]`, for seeded schedules: that share of messages (requests, sends, outputs, duplicates) or of disk operations (writes and reads) takes its delay from the second range, so that a message can be later than a timeout and a disk can stall for longer than a round trip. The choice is a recorded draw of 100 and the delay is a recorded draw, like every other. Writes still sync in issue order, so a stalled write holds back the ones behind it.
* **A new role** (for example a random number, a second disk, a failed read) is three edits: the role name in `schema.py`, its behavior in `World.effect`, and its equation in `environment_module`. A role whose result is a nondeterministic choice should draw it with `draw.choose`, which seeded runs, replay and exploration already handle; in Maude it needs a rule, not an equation, because effects are applied equationally.
* **A new environment rule** is a method of `World` with a subclass in `tool/sim/mutants.py` that breaks it and a line in `tool/sim_check.py` that tells the two apart. `run`, `script`, `replay`, `explore` and `check.maude_agreement` take `world=`; `maude_agreement` also takes `edit=` to rewrite the Maude text.
* **Capacities** are declared in the manifest shape and built by `<init>`. The compiler rejects a step whose state does not fit the declared shape and names the path.
* **Checks** are composed in the example's `check.py` from `tool.check`. Keep at least one mutant per invariant, per witness and per checker; `examples/accepted_job/check.py` fails if a declared invariant has none.

## 6. What the retained checks establish

| Command | Establishes |
|---|---|
| `python3 -m experiments.branching_vm.check` | The four VM programs still specialize to the same block counts and answers through the generalized evaluator. Its retained gcd residual was regenerated because the modulus is now computed once. |
| `python3 -m tool check kernel` | Native equals shen-jit on 9,600 rows of [kernel/spec.shen](kernel/spec.shen), including traps, and `node_init` and the executable give the same initial state; on 1,780 rows of every comparison and arithmetic operator at small, negative and extreme operands (455 of them traps), also through a sanitizer build of the generated C; a step whose recursion is controlled by runtime data becomes a residual loop and agrees on 3,200 rows; a loop entered with `true`, `1`, `false` and `0` is four blocks; 7 sources outside the fragment are refused with a reason; 119 seeded random programs agree on 7,140 rows; the Maude translation agrees with shen-jit on 762 calls. Mutants: swapped clauses, an undeclared symbol, a compiler with `<=` and `>=` swapped (caught by the edge rows and by the random programs), a compiler whose block names ignore types (caught by the loop and by the random programs), a translation with one operator changed. Binding times and sharing as before. |
| `python3 -m tool check sim` | On a probe node with four effects in one step: 200 seeds deterministic and replayable; each step changed the disk queue and the outputs in flight by exactly its applied effects, with nodes dying at every cut; drop and dup take no time; replay rejects 10 edits of a trace, a cut script and three abuses of an error trace; Maude and the simulator reach the same observations with a crash, a drop and a duplicate and up to four writes pending; five broken simulators and three edited Maude models are each told apart. The optional profile keys, on the gossip node ([sim_options_check.py](sim_options_check.py)): timer skew and clock rate give the expected firing times and every drawn skew is the recorded draw; one-way cuts end as expected in 6 scenarios; with 0, 1 and unbounded timer events Maude and the simulator reach the same nested observation sets; with a slow share of 30% about that share of messages over 50 seeds takes the slow delay, each one the recorded draw and each delivery at the time its draw gave, and on the probe node a stalled disk syncs both writes of a step late and in order; four simulators and one Maude model that ignore a key are told apart. |
| `python3 -m tool check accepted_job` | See [examples/accepted_job](examples/accepted_job/README.md). |
| `python3 -m tool check gossip` | Three instances of one compiled step with sends, timers, crashes, drops, duplicates and partitions: deterministic, every trace replays, refining shen-jit on simulated and searched pairs; Maude agrees on two-node bounds with a drop, with a crash and with a duplicate; two mutants are caught. |
| `python3 -m tool check workflow` | See [targets/workflow](../targets/workflow/README.md). |
| `python3 -m tool check raft`, `python3 -m targets.raft.check mutants` | See [targets/raft](../targets/raft/README.md). |
| `python3 -m tool check solo5-host`, `python3 -m tool check solo5` | See [solo5/](solo5/README.md). |
| `python3 -m tool check solo5-cluster-host`, `python3 -m tool check solo5-cluster` | Three Raft servers as three processes, the harness as their network. See [solo5/](solo5/README.md#a-cluster). |

A one-off run, not retained: 895 further random programs (seeds 120 to 1019, 53,700 rows) also agreed with shen-jit.

Solo5: [solo5/](solo5/README.md) is an effect shim written against the Solo5 API, built as a unikernel by a Nix derivation and as a host process, with scripted runs of both (kills included) checked against the simulator by `python3 -m tool check solo5` and `solo5-host`. That README says which environment rules hold under which tender and what a returned block write is worth. The same driver carries `send` and `recv` between nodes with the simulator's addressing, and `python3 -m tool check solo5-cluster` runs three Raft servers on it ([A cluster](solo5/README.md#a-cluster)). The generated code uses only `sigsetjmp` (without the signal mask), integer arithmetic and the compiler's overflow builtins; a unikernel has no C library, so its build takes `sigsetjmp` from the compiler's builtins ([solo5/freestanding/setjmp.h](solo5/freestanding/setjmp.h)).
## 7. Generated schedules (Hegel)

[sim/hegel.py](sim/hegel.py) puts [Hegel](https://hegel.dev) where the seed was. The simulator already takes every nondeterministic decision from outside: the next action, and the integers an action draws through a `Draw`. A Hegel test case answers both, plus one question the seeded schedule never asks (go on or stop here), so Hegel generates the schedule, the faults and the workload, and its shrinker minimizes a failing run. The result is an ordinary `sim-trace/2` record that `sim.replay` reproduces byte for byte with no Hegel involved.

```python
from tool.sim import hegel
found = hegel.falsify(native, workload, profile, inits, invariants=["inv.ok-is-durable"],
                      cases=200, seed=0)
found["failure"]    # None, or the invariant (or "sim.error") that failed
found["trace"]      # None, or the shrunk failing trace
hegel.replay(native, workload, inits, found["trace"], found["trap"])
```

* **Where it comes from.** The official Python frontend, `hegeltest` 0.5.2 on PyPI, which bundles the libhegel 0.53.2 engine. [nix/hegel.nix](../nix/hegel.nix) fetches the published cp314 wheel by hash for each of the flake's systems; nothing is compiled. The core simulator does not import it.
* **Questions.** `pick` asks what `sim.pick` asks, at the same profile rates: a fault, a restart, the workload, otherwise whatever is due first. It adds a small chance that any queued item overtakes the one that is due, as it may in a scripted trace. `HegelDraw` answers `choose` and `delay`. Each step is one Hegel span that starts with the decision to go on, so the shrinker can delete a step whole.
* **Simplest answers.** Every question is put so that false, 0 or the lowest value is the quiet answer: stop, no fault, no crash inside the step, nothing persisted, the shortest delay. Shrinking moves a failure toward a short fault-free schedule in time order.
* **Failures.** A case fails when a named Shen invariant is violated or the run ends in a `SimError` (the failure `sim.error`; `traps=False` leaves those out and counts them in `trapped`). The first failing case fixes the failure that is pursued, and from then on a run fails only by that one. Otherwise Hegel sees one failure where there may be several and its shrinker moves between them: on a specification with two faults the first trace and the shrunk one were different bugs. Invariants see neither times nor draws, so verdicts are cached by step sequence: thousands of shrinking runs cost a few hundred shen-jit calls.
* **Traps.** A `sim-trace/1` record has no step for an action that raised a `SimError`, so a trace that ends `error: ...` holds only the steps before the trap, and `sim.replay` takes its `end` on trust. `falsify` therefore returns the trapping `[action, draws]` beside the trace, and `hegel.replay` applies it after the recorded steps and requires the recorded error.
* **Reproducible.** The result is a function of the arguments, wall time aside. `falsify` gives Hegel every one of its settings (`PINNED`, the seed, the case count, the phases) and refuses to run if a Hegel version has a setting it does not give, because Hegel takes an unset setting from `HEGEL_*` variables, a `hegel.toml` or CI detection. It uses no example database: nothing is saved and no earlier failure is replayed. The step under test may be the shared library or, with `NODE_TARGET=wasm`, the wasm module; on this machine both give the same traces.
* **Coverage.** A run that finds nothing and stops short of `cases`, because Hegel ran out of distinct schedules, returns `exhausted`. `cases` below 1 is an error.

`check accepted_job` ends with this section. 200 generated schedules of the specification hold every invariant. Each of the three mutants is found; the result must be shorter than the first failure, no longer than the length retained in `HEGEL_SHRUNK`, and reached by runs after the first failure; it replays byte for byte on the mutant, is rejected on the unedited binary, still violates the named invariant, and a second run gives the same bytes. Seed 0, 200 cases, aarch64-darwin (the Linux wheels are fetched by hash but the check has not been run on Linux):

| Mutant | Found at case | Hegel shrinks to | Hand shrinker, same failure | Hand shrinker, retained seed |
|---|---|---|---|---|
| `reply-before-ack` | 2 (28 steps) | 5 steps, 1164 runs | 5 | 5 |
| `insert-without-key-check` | 2 (31 steps) | 11 steps, 2153 runs | 10 | 10 |
| `reload-ignores-durable-row` | 4 (27 steps) | 12 steps, 4192 runs | 17 | 14 |

Neither shrinker dominates. `check.shrink` only deletes steps and stops at a 1-minimal trace; Hegel also changes choices, and stops where its passes find nothing smaller. Over seeds 0 to 5 Hegel's result is 5 steps every time for the first mutant, 10 to 17 for the second and 12 to 20 for the third.

A fourth mutant, used here only, deletes the conflict clause of `job.decide`, so a second digest for a stored key has no result. Hegel finds the trap and shrinks the schedule that reaches it from 18 steps to 9. Those 9 steps also replay on the unedited binary, so the check replays the trapping step: it must raise the recorded error on the mutant, and the unedited binary, a rewritten `end` and a missing trapping step must each be rejected.

Seeded faults the section must reject, all of which passed before they were retained:

* Hegel's shrink phase off (`shrink=False`): the first failure comes back unshrunk and the three shrinking conditions say so.
* `HEGEL_PHASES`, `HEGEL_BACKEND`, `HEGEL_STOP_ON_FIRST_FAILURE`, `HEGEL_REPORT_MULTIPLE_FAILURES`, `HEGEL_SEED`, `HEGEL_TEST_CASES`, `HEGEL_DERANDOMIZE`, `HEGEL_DATABASE` and `CI` set against the run: the same bytes in the same number of runs, and no database directory.
* Two faults in one binary. A trap with `reply-before-ack`, asked for `inv.ok-is-durable`: the trap comes first and stays the failure; with `traps=False` the first and the shrunk trace both violate the invariant. `reply-before-ack` with `insert-without-key-check`: the invariant pursued is violated by the first and by the shrunk trace.
* A profile with one schedule and 100 cases asked for returns `exhausted`; zero cases is refused.

Flake checks: `hegel-step` runs `check accepted_job` on the host target and `wasm-step` runs it on the wasm module.

## 8. Real host

`python3 -m tool.host host.json` runs one node as an OS process: it loads `node.wasm` in wasmtime and gives each role its real meaning. It reads the manifest and acts on roles only, like the simulator. The module still imports nothing, so everything nondeterministic reaches the node as an event, and the host writes every event down.

```json
{"manifest": "node.json", "wasm": "node.wasm", "node": 0, "init": [1, 0, 0],
 "data": "node0", "client": ["127.0.0.1", 7000],
 "peers": [["127.0.0.1", 7100], ["127.0.0.1", 7101]]}
```

`init` is the state integers of `(<init> Node NodeCount)`; `peers` lists every node's peer address, this node's included. `tool.host.bundle` compiles a specification to such a bundle and `tool.host.Cluster` starts and kills its processes on loopback.

| Role | What the host does |
|---|---|
| `restart` | On every start of the process the state is `init` and `restart` is the first event. The host has no shutdown: every stop is a crash. |
| `request` | One JSON list per line, `["submit", 0, 7, 11]`, on the client TCP port. Only a declared `request` event with well-typed fields is delivered, a number being an integer that fits in 64 bits; any other line is dropped and costs the host nothing. A line is at most 64 KiB: a sender that goes past that without an end of line is disconnected. The peer port reads the same way. |
| `output` | The effect as one JSON line to every client connected at that moment. At most once: with no client connected it is lost. |
| `send`, `recv` | One JSON line on a TCP connection to the peer port of `Dest`, carrying the `recv` event and the place of the send. At most once: if the peer cannot be reached now the message is dropped. |
| `disk-write` | Handed to the disk thread, which appends the row to `disk.log` and calls `fsync`; only when `fsync` has returned does the `disk-ack` event exist. Effects after the write in the same step do not wait for it. |
| `disk-read`, `disk-read-result` | The disk thread, in the order asked, scans `disk.log` for the last row with the key. A read therefore sees every write issued before it. |
| `timer-set`, `timer-cancel`, `timer` | A deadline on the monotonic clock, `Delay` in milliseconds. A timer is never queued, so a cancel or a replacement always wins. Timers die with the process. |
| `clock-read`, `clock` | `Now` is the monotonic clock in milliseconds. It never goes back while the machine is up, and starts again when the machine does. |

`fsync` is `fsync(2)`. On Darwin that does not flush the drive's cache; `HOST_FULLFSYNC=1` uses `F_FULLFSYNC`. `HOST_CRASH=point:n` makes the host `kill -9` itself on the n-th pass through one point: `log-torn` (half a log record written), `logged` (record durable, no effect acted on), `effect` (between two effects of one step), `disk-torn` (half a row written), `synced` (row durable, no acknowledgement). `log-unsynced` and `disk-unsynced` make the sync of that file fail instead; a failed write or sync on either thread, and anything else that stops the disk thread, ends the process the same way. `HOST_CLOCK_ZERO=1` counts the clock from the start of the process, which is what a reboot of the machine does to the readings.

### The event log

Per node the data directory holds two append-only files of checksummed records ([host/wal.py](host/wal.py)): one line each, the CRC-32 of the body in eight hex digits, a space, compact JSON.

```
events.log   {"seq": 0, "boot": {"node": 0, "nodes": 1, "init": [...], "wasm": "<sha256 of node.wasm>"}}
             {"seq": 4, "event": ["submit", 0, 7, 11], "cause": null,
              "post": [[["free", 0, 0], ["free", 0, 0]], ["writing", 0, 0, 7, 11, 0], 1],
              "effects": [["write", 0, 0, 7, 11]]}
             {"seq": 5, "event": ["written", 0], "cause": [4, 0], "post": ..., "effects": [["reply", 0, "ok", 0]]}
disk.log     [4, 0, 0, 7, 11]
```

For each event the host steps the node, appends the event with the state and effects the step returned, calls `fsync`, and only then acts on the effects. `cause` is the effect that produced the event, as `[seq, index]` (`[node, seq, index]` for a message); a request and a restart have none. A durable row begins with the place of its `disk-write` effect, so the two files can be read against each other. A step with no result is logged as `"trap": true` and the process exits.

A record is appended with one write, so a kill or a power loss can leave only a prefix of the last record: bytes after the final newline. That *torn tail* is the one kind of damage that is accepted. In `events.log` it is an event the node stepped on whose effects never left the process, and the process is dead; in `disk.log` it is a write nobody was told about. A write can also come back short or fail with the process alive (a full disk, a quota, a size limit), and that leaves the same bytes: the host then kills itself before it acts on anything, so that a torn tail means the same thing however it was made. The host cuts both off when it starts, before appending. A complete line that fails its checksum is corruption, wherever it is.

### Conformance

`python3 -m tool.host.conform node.json node0 node1 ...` judges a run from the files alone ([host/conform.py](host/conform.py)).

* **Causality.** Every event other than a request or a restart names its cause, and the cause must be an effect of the right role, earlier, with the same token, key, timer or payload. An acknowledgement, a read result, a timer and a clock reading must be caused within their own segment: a kill takes unacknowledged writes, armed timers and reads in flight with it. A read result must be what `disk.log` held before the read. Every durable row must be a write the log holds, in order. No cause produces two events. Clock readings may not go back within a segment; across a boot record nothing is required of them, because a process that starts again may be on a machine that started again.
* **Refinement.** A boot record starts a segment: the state is `init` and, if the manifest has a `restart` event, it is the first event. From there each record's state before is the previous record's state after, and `check.refinement` requires the Shen source in shen-jit to give the recorded state and effects at every record.
* **Invariants.** The logs become one trace in the simulator's form, `[Kind Node Event Effects World]`, and the manifest's invariants are evaluated on it unchanged. Nodes are interleaved in an order that puts every send before its receive. A request is a `client` step followed by a `deliver`. A row enters `World` at a `sync` step placed where the host logged the acknowledgement, which is the first moment anyone outside the disk knows `fsync` returned; a row that was written but never acknowledged enters at the `crash` step that ends its segment if `disk.log` holds it, and is otherwise a lost write. The end of a log is a crash. All effects of a record count as having happened, which is the unfavourable reading when the kill came between them.

A torn tail is dropped and counted in the result (`torn`, `torn_rows`). A data directory with no complete record in `events.log` (a mistyped path, a node that never booted) is a failure: there is no run to judge. A record with a good checksum and the wrong form is a failure of the log, reported like any other.

`--received N=FILE` adds what one client of node `N` read from its connection: each output must be an output effect in that node's log, and may not have been read more often than the log emitted it. One file is one client holding one connection at a time; two clients are two files, and the option takes one file per node.

### The retained checks

`python3 -m tool real accepted_job` ([examples/accepted_job/real.py](examples/accepted_job/real.py)) runs the node on loopback under a client that submits two keys with two digests and retries on silence. The node is killed with `kill -9` at random moments after a request leaves, and by `HOST_CRASH` at each of the five points; files with a torn tail are copied and checked as the kill left them. After each run the logs must conform, and every reply the client received must be an effect in the log and, if `ok`, a row in `disk.log`. Teeth: a passing run's files with one state, effect, event or cause edited (checksums recomputed), one record removed, one byte changed, a complete but short final record, or one row added to `disk.log` are each rejected, as are records, causes, an initial state and a row of the wrong form, a directory with no log, and an output received once more than it was emitted. The host is sent lines it must drop (numbers outside 64 bits, 65535 open brackets, events only the host may make, ill-typed fields), each followed by a request it must still answer, and two senders it must disconnect (a line of 200000 brackets, 4 MiB without an end of line); the log must hold the requests and nothing else. A run with `events.log` limited in size (`RLIMIT_FSIZE`) inside the record that carries the reply must end with the host dead, half a record, and no reply at the client. A run whose first sync of `disk.log` fails must end with the host dead, the write unacknowledged and no reply at the client. Of two writes of one segment, `conform.py` must accept neither, the first or both as durable, and reject the second alone; it must also reject a read that was served, and missed, while a write issued before it in the segment is not durable, and acknowledgements or read results delivered in another order than their effects were issued, or with one skipped. Under a manifest with no acknowledgement event, the disk of the trace must hold a write by the time a read issued after it is answered. Each of the three mutants of `check.py` is run for real and rejected twice, by refinement against `spec.shen` and, judged against its own source, by the invariant named for it.

`python3 -m tool real heartbeat` ([examples/heartbeat/](examples/heartbeat/)) is two nodes that ping each other on timers and read the clock; it exists to exercise `send`, `recv`, the timer roles and `clock-read`, and the interleaving of two logs. Its last restart is of node 0 with `HOST_CLOCK_ZERO`: the readings after it are below every reading before it and the logs must conform, while one reading set back inside a segment must not. Heartbeat has no `check.py`: it is not run under the simulator or Maude. Both are the flake check `real-host`.

## 9. Three tiers

The same compiled step can run in three places. Each tier judges it with the same two questions, refinement of the Shen source and the Shen invariants, and each can show something the one before cannot. AcceptedJob is in all three. Heartbeat is in the second and third only.

**Status of the third tier: UNKNOWN.** `real-vm` and `real-vm-mutant` have never been built or booted. They were written on a machine with no Linux builder; what has been observed is that both evaluate for `x86_64-linux` and `aarch64-linux`, that their scripts pass the test driver's type check and lint run by hand, and that `packed-node` passes on loopback. Everything this section says about the machines is what the tests are written to do, not a result. The first run may well fail on an assumption in the script (the name `eth1`, the 50 ms bound under netem, `iptables` by host name, `sch_netem` in the test kernel).

| Tier | Run | What is real | What it can show | What it cannot show |
|---|---|---|---|---|
| Simulator | `tool check <example>` | The step. Clock, network, disks, crashes and schedule belong to `sim/`. | Every schedule within a bound (Maude and the explorer agree on the reachable observations), seeded schedules that replay byte for byte, a minimal trace for each mutant. | Anything about an operating system. Its disk becomes durable when the simulator says so, and its crash is an assignment. |
| Loopback processes | `tool real <example>`, flake checks `real-host` and `packed-node` | The process, its sockets, files, `fsync` call and clock, and `kill -9`, also at five chosen points inside the host. | That the host gives the roles their meaning: a record is on disk before its effects leave, a torn record is cut and nothing else is forgiven, and logs of real runs refine the source. | That `fsync` did anything. A killed process loses its memory and the kernel keeps every byte it was handed, so a host that never synced would pass. The network is one kernel's loopback: nothing is lost, delayed or cut. The schedules are the few the kernel happened to choose. |
| NixOS machines | flake checks `real-vm` and `real-vm-mutant` | One kernel per node, a virtual network between them, a virtual disk under ext4, systemd. | Once run: that the packaged service survives what the test driver does to it from outside: `systemctl kill -s KILL`, the machine's exit (the guest's page cache is gone, so only what `fsync` pushed to the disk remains), a cut link, `iptables` drops between two nodes, `tc netem` delay and loss. | Any schedule on demand: it shows the handful it ran, once each, with no replay. The power loss is QEMU exiting, so the host's own cache and a real drive's write cache are not tested. Nothing about more than three machines, or about time longer than a test. |

A failure found in a higher tier is a log, and a log is not a schedule: to keep it, write the history as a simulator trace or a mutant, where it replays.

### Packages and the service

```
packages.<system>.accepted_job                    share/node/{node.wasm,node.json,inits.json,spec.shen,invariants.shen}
packages.<system>.accepted_job-reply-before-ack   the same from one mutant of check.py     bin/node-host
packages.<system>.heartbeat                       packed for two nodes
packages.<system>.node-runtime                    bin/node-host, bin/node-run <module under tool> ...
packages.<system>.node-conform                    bin/node-conform: host/conform.py with its shen-jit
```

`share/node` is what [host/pack.py](host/pack.py) writes: the module, the manifest, the state integers of `(<init> Node Nodes)` for every node, and the sources conformance is judged against. `bin/node-host <node> <data directory> <client host:port> <peer host:port> ...` runs one node of it; it refuses a number of peers the package was not packed for. [../nix/module.nix](../nix/module.nix) (`nixosModules.default`) turns that into a unit:

```nix
services.shen-node.job = {
  package = self.packages.${system}.accepted_job;
  node = 0; clientPort = 7000; peerPort = 7100;      # peers = [ "node0:7100" "node1:7100" ] for several
  openFirewall = true;
};
```

The unit is `shen-node-<name>.service`, with user `shen-node`, state directory `/var/lib/shen-node/<name>` (the event log and the durable file), `Restart=always` after 100 ms and no start limit: the host has no shutdown, so systemd's restart is the specification's `restart` event.

Two commands are the client side. `node-run host.ask <host:port> <seconds> '<request>' [received.json]` sends one request and prints the output that answers it. `node-run examples.accepted_job.load <record.json> <host:port> <answers> <pause> <seconds> [seed]` is the retrying client of `real.py`: a submission is sent under a new request number until that number is answered. Both keep every output they read, and `node-conform --received N=FILE` requires each of them to be an output effect in the log of node `N`. The host makes a record durable before acting on its effects, so an output a client holds that no record holds means a record was lost after `fsync` returned.

### The machine tests

Not yet run (see the status above). [../nix/vm.py](../nix/vm.py) is the script of `real-vm`: a client machine and two node machines. Each node machine runs its own AcceptedJob node (one node, its own disk; AcceptedJob has no messages between nodes) and one of the two heartbeat nodes, which are one system and the only place `send` and `recv` cross the network.

| Step | Fault | Asserted while running |
|---|---|---|
| 1 | `node0.crash()` directly after the client received its first `ok`, then `start()` | The durable file is not empty after boot. |
| 2 | `systemctl kill -s KILL` six times under a workload | systemd restarted the node at least three times; a submission had to be retried. |
| 3 | `node0.block()` for four seconds under a workload, `unblock()` | No submission is answered while the link is cut; the workload finishes after. |
| 4 | `tc qdisc add dev eth1 root netem delay 60ms loss 15%` on node1, a kill under it | The fastest answer takes at least 50 ms, and longer than without the qdisc. |
| 5 | `iptables -I INPUT -s <peer> -j DROP` on both heartbeat nodes, then removed | Neither count of pings received moves during the partition; both move after. |
| 6 | netem between the heartbeat nodes, a kill of one | Pings still arrive. |
| 7 | `node1.crash()` and `start()` with node0 still pinging | Pings resume in both directions. |
| 8 | `stop` to both | A cancelled timer stays silent. |

Then the units are stopped, every node's `events.log` and `disk.log` and the client's records are copied out of the machines into the test's output, and `node-conform` runs on them on the driver: three runs (AcceptedJob on node0, on node1, and the two heartbeat logs together), each with `--wasm` and `--received`. The test passes only if all three exit 0 with the expected segments. Steps 1 and 7 are where `fsync` would be tested: an `ok` that reached the client, or a ping that reached the other node, must be in a log that lost its machine. Step 7 also restarts node1's monotonic clock, which is why conformance requires clock readings to be ordered within a segment only; on loopback that case is `HOST_CLOCK_ZERO` in `tool real heartbeat`. Nothing in this tier yet shows that the power-loss steps have teeth: there is no deployment of a host that skips `fsync`.

`real-vm-mutant` ([../nix/vm-mutant.py](../nix/vm-mutant.py)) is the teeth. One node machine runs the package compiled from `reply-before-ack`; the test passes only if `node-conform` on its log exits non-zero with a refinement failure against `spec.shen`, and, judged against the mutant's own source, reports `inv.ok-is-durable`.

`packed-node` ([../nix/packed.py](../nix/packed.py)) is the part of this that runs anywhere: the same packages, launchers, client commands and `node-conform` invocations on loopback, with `kill -9` and the script in the place of systemd. It checks that the mutant is rejected for those two reasons, that one forged output in `--received`, the same outputs received twice over, and a directory with no log are rejected, and that a two-node package refuses to start as one node. It says nothing about the machines.

```sh
nix build .#checks.x86_64-linux.real-vm .#checks.x86_64-linux.real-vm-mutant -L   # or aarch64-linux; needs KVM
nix build .#checks.x86_64-linux.real-vm.driverInteractive && ./result/bin/nixos-test-driver   # step by hand
```

The logs are in `result/node0/job`, `result/node1/heartbeat`, `result/client` and so on.
