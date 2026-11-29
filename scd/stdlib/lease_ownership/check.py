"""Full multi-rung verification of NAT lease ownership on freestanding WASM.

Run: nix develop -c python3 -m scd.tests.test_lease_ownership
"""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from tool import check, sim
from tool.check import CheckFailure, require
from tool.compile import build
from tool.host import Client, Cluster, bundle
from tool.host.conform import conform
from tool.schema import Schema
from tool.sim import hegel
from tool.wasm import Wasm

HERE = Path(__file__).parent
SEEDS = 60
HEGEL_CASES = 120
HEGEL_SEED = 0
LOOPBACK_RUNS = 4
INVARIANTS = ("inv.single-live-owner", "inv.recovered-deadline-covers")

PROFILE = sim.profile(
    budget={"crash": 2, "drop": 2, "dup": 2},
    max_steps=160,
    fault_rate=0.08,
    crash_mid_rate=0.05,
    restart_rate=0.35,
    client_rate=0.35,
)

# Tooth 1: grant takeover regardless of the prior effective deadline.
PREMATURE_MUTANT = {
    "name": "premature-takeover",
    "old": "(if (>= Now Eff)",
    "new": "(if (>= Now 0)",
    "invariant": "inv.single-live-owner",
}

# Tooth 2: recovery restores only the idle deadline, dropping the reservation deadline.
DROP_RESERVATION_MUTANT = {
    "name": "drop-reservation-deadline",
    "old": "(lease.max (lease.max Idle Resv) Recov)",
    "new": "Idle",
    "invariant": "inv.recovered-deadline-covers",
}


class LeaseSession(sim.Workload):
    """Operator/peer events for the lease table, injected through the simulated network."""

    def __init__(self, steps=10):
        self.steps = steps

    def initial(self, profile):
        return (0, self.steps)

    def actions(self, world):
        if world.client[1] <= 0:
            return []
        acts = []
        for key in (1, 2):
            for idle, resv in ((2, 5), (5, 2)):
                acts.append(("allocate", key, 1, 7, idle, resv))
            acts.append(("replicate", key, 2, 7, 3, 6))
            acts.append(("takeover", key, 2, 3, 3))
            acts.append(("lookup", key))
        for delta in (1, 3, 6):
            acts.append(("advance", delta))
        return acts

    def apply(self, world, action, draw):
        req, remaining = world.client
        tag, *fields = action
        event = (tag, req, *fields)
        world.request(0, event, draw)
        world.client = (req + 1, remaining - 1)
        return {"node": 0, "event": event}


def loopback_script(seed, *, premature=False):
    """Events for real OS-process runs; the premature script takes over immediately."""
    if premature:
        return [("allocate", 0, 1, 1, 7, 2, 5), ("takeover", 1, 1, 2, 3, 3), ("lookup", 2, 1)]
    return [
        ("allocate", 0, 1, 1, 7, 2 + seed % 2, 5),
        ("replicate", 1, 2, 2, 7, 3, 6),
        ("takeover", 2, 1, 2, 3, 3),  # too early: Now 0 < 5
        ("lookup", 3, 2),
        ("advance", 4, 6),
        ("takeover", 5, 1, 2, 3, 3),  # Now 6 >= effective deadline
        ("lookup", 6, 1),
        ("takeover", 7, 2, 3, 2, 2),  # standby promotion once its deadline passes
        ("lookup", 8, 2),
    ]


def mutate(source, mutant):
    require(source.count(mutant["old"]) == 1, f"mutation site not unique: {mutant['old']!r}")
    return source.replace(mutant["old"], mutant["new"])


@contextmanager
def wasm_target():
    old = os.environ.get("NODE_TARGET")
    os.environ["NODE_TARGET"] = "wasm"
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("NODE_TARGET", None)
        else:
            os.environ["NODE_TARGET"] = old


def build_wasm(schema, directory, source=None):
    with wasm_target():
        binary = build(schema, directory, source)
    require(isinstance(binary, Wasm), "expected freestanding Wasm build")
    require(len(binary.module.imports) == 0, f"WASM module has imports: {binary.module.imports}")
    return binary


def violations(schema, traces):
    return [[name for name, _ in bad] for bad in check.invariants(schema, traces)]


def run_simulation(schema, binary, report):
    workload = LeaseSession(steps=12)
    traces = [sim.run(binary, workload, PROFILE, seed) for seed in range(SEEDS)]
    ends = sorted({t["end"] for t in traces})
    require(ends == ["quiescent"], f"simulation: runs ended {ends}")
    steps = sum(len(t["steps"]) for t in traces)

    again = [sim.run(binary, workload, PROFILE, seed) for seed in range(SEEDS)]
    require(
        [sim.dumps(t) for t in again] == [sim.dumps(t) for t in traces],
        "determinism: rerun produced different trace bytes",
    )
    for trace in traces:
        sim.replay(binary, workload, trace)
    check.effects_applied(schema, traces)

    pairs = check.step_pairs(traces)
    count = check.refinement(schema, binary, pairs)

    bad = [(n, names) for n, names in enumerate(violations(schema, traces)) if names]
    require(not bad, f"invariants violated on seeds: {bad[:5]}")

    digest = hashlib.sha256("".join(sim.digest(t) for t in traces).encode()).hexdigest()[:16]
    report(
        f"simulation + refinement: {SEEDS} seeds, {steps} steps, {count} distinct (state, event) "
        f"pairs refined against shen-jit; both Shen invariants hold; sha256 {digest}"
    )


def run_hegel_healthy(binary, report):
    healthy = hegel.falsify(
        binary, LeaseSession(steps=10), PROFILE, cases=HEGEL_CASES, seed=HEGEL_SEED
    )
    require(healthy["trace"] is None, f"hegel: unedited spec violated {healthy['violated']}")
    require(
        healthy["cases"] == HEGEL_CASES and not healthy["exhausted"],
        f"hegel: ran only {healthy['cases']} cases (exhausted={healthy['exhausted']})",
    )
    report(
        f"hegel healthy: {healthy['cases']} generated schedules "
        f"({healthy['evaluations']} distinct), all invariants hold ({healthy['seconds']:.1f}s)"
    )


def run_hegel_mutant(work, schema, clean_binary, mutant, report):
    name, wanted = mutant["name"], mutant["invariant"]
    broken = build_wasm(schema, work / f"mutant_{name}", mutate(schema.source, mutant))

    workload = LeaseSession(steps=10)
    found = hegel.falsify(
        broken, workload, PROFILE, invariants=[wanted], cases=HEGEL_CASES, seed=HEGEL_SEED
    )
    trace, first = found["trace"], found["first"]
    require(trace is not None, f"hegel {name}: no failing schedule found in {HEGEL_CASES} cases")
    require(found["failure"] == wanted, f"hegel {name}: expected {wanted}, got {found['failure']}")
    require(trace["format"] == sim.FORMAT, f"hegel {name}: not a {sim.FORMAT} trace")

    replayed = sim.replay(broken, workload, trace)
    require(sim.dumps(replayed) == sim.dumps(trace), f"hegel {name}: replay changed trace bytes")
    require(
        [wanted in names for names in violations(schema, [replayed, first])] == [True, True],
        f"hegel {name}: replayed or first trace does not violate {wanted}",
    )
    require(
        len(trace["steps"]) <= len(first["steps"]) and found["executions"] > found["cases"],
        f"hegel {name}: shrinking did not run ({len(first['steps'])} -> {len(trace['steps'])})",
    )

    try:
        sim.replay(clean_binary, workload, trace)
    except sim.Divergence:
        pass
    else:
        raise CheckFailure(f"hegel {name}: mutant counterexample replayed on unedited spec")

    try:
        check.refinement(schema, broken, check.step_pairs([trace]))
    except CheckFailure:
        pass
    else:
        raise CheckFailure(f"hegel {name}: refinement accepted mutant binary against unedited spec")

    report(
        f"hegel tooth [{name}]: {wanted} falsified at case {found['cases']} "
        f"({len(first['steps'])} steps) -> shrunk to {len(trace['steps'])} steps "
        f"in {found['executions']} runs ({found['seconds']:.1f}s); "
        f"replays deterministically (sha256 {sim.digest(trace)[:16]}) and diverges on unedited WASM"
    )


def run_loopback_session(packed, directory, seed, *, premature=False, with_crash=True):
    cluster = Cluster(packed, directory)
    client = Client(cluster.clients[0])
    events = loopback_script(seed, premature=premature)
    kills = 0
    try:
        cluster.start(0)
        for idx, event in enumerate(events):
            req = event[1]
            if with_crash and idx == 4:
                cluster.kill(0)
                kills += 1
                cluster.start(0)
            for _ in range(25):
                client.send(event)
                reply = client.wait(lambda o, r=req: o[:2] == ("reply", r), 0.4)
                if reply is not None:
                    if reply[2] == "not_ready":
                        continue
                    break
            else:
                raise CheckFailure(f"loopback seed {seed}: request {event} was never answered")
    finally:
        cluster.stop()
        client.close()
    return {"data": cluster.data, "got": list(client.got), "kills": kills}


def run_loopback_wal(work, schema, report):
    packed = bundle(schema, work / "loopback_clean")
    total_events = total_kills = 0
    for seed in range(LOOPBACK_RUNS):
        facts = run_loopback_session(packed, work / f"loop_run_{seed}", seed)
        found = conform(schema, facts["data"], module=packed["wasm"], received={0: facts["got"]})
        require(not found["violations"], f"loopback seed {seed}: invariants violated: {found['violations']}")
        require(
            found["segments"] == facts["kills"] + 1,
            f"loopback seed {seed}: expected {facts['kills'] + 1} segments, got {found['segments']}",
        )
        total_events += found["events"]
        total_kills += facts["kills"]
    report(
        f"loopback WAL host (unedited): {LOOPBACK_RUNS} OS-process runs, "
        f"{total_events} logged events, {total_kills} kill -9 restarts; "
        f"conform.py verified refinement, causality, and both Shen invariants"
    )

    source_path = work / "premature_mutant.shen"
    source_path.write_text(mutate(schema.source, PREMATURE_MUTANT))
    mutant_packed = bundle(schema, work / "loopback_mutant", source=source_path.read_text())
    facts = run_loopback_session(
        mutant_packed, work / "loop_mutant_run", 0, premature=True, with_crash=False
    )
    try:
        conform(schema, facts["data"], module=mutant_packed["wasm"], received={0: facts["got"]})
    except CheckFailure as failure:
        require(str(failure).startswith("refinement"), f"loopback mutant: wrong rejection: {failure}")
    else:
        raise CheckFailure("loopback mutant: conform.py accepted mutant logs against unedited spec")

    found = conform(
        schema, facts["data"], source_file=source_path,
        module=mutant_packed["wasm"], received={0: facts["got"]},
    )
    violated = [name for name, _ in found["violations"]]
    require(
        "inv.single-live-owner" in violated,
        f"loopback mutant: expected inv.single-live-owner violation, got {violated}",
    )
    report(
        "loopback WAL tooth [premature-takeover]: conform.py rejected mutant logs "
        f"for refinement against spec.shen AND detected {violated} against mutant source"
    )


def main(report=print):
    schema = Schema(HERE / "node.json")
    with TemporaryDirectory(prefix="scd-lease-wasm-") as tmp:
        work = Path(tmp)
        binary = build_wasm(schema, work / "spec")
        report(
            f"compiled freestanding WASM (0 imports): {binary.stats['wasm_bytes']} bytes, "
            f"ir_nodes={binary.stats['ir_nodes']}, slots={binary.stats['slots']}, "
            f"blocks={binary.stats['blocks']}, c_lines={binary.stats['c_lines']}"
        )
        run_simulation(schema, binary, report)
        run_hegel_healthy(binary, report)
        run_hegel_mutant(work, schema, binary, PREMATURE_MUTANT, report)
        run_hegel_mutant(work, schema, binary, DROP_RESERVATION_MUTANT, report)
        run_loopback_wal(work, schema, report)
    report("lease_ownership: ok")


if __name__ == "__main__":
    main()
