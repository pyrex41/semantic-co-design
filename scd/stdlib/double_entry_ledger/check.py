"""Full multi-rung verification of the double-entry spot trading ledger on WASM.

Run: nix develop -c python3 -m scd.tests.test_trading_wasm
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

from scd.roles.app.exchange_session import (
    EXCHANGE_PROFILE,
    ExchangeSession,
    loopback_script,
)

HERE = Path(__file__).parent
SEEDS = 60
HEGEL_CASES = 120
HEGEL_SEED = 0
LOOPBACK_RUNS = 4

# Killer Tooth 1: Historical pre-opening adjustment bug ($100 reported balance vs $101 journal).
# Removing the `Opened` guard on `ledger.adjust` lets an adjustment post before `opening`;
# when `opening` arrives, it overwrites Balances while adding to Journal, breaking conservation.
PRE_OPENING_MUTANT = {
    "name": "pre-opening-adjustment",
    "old": "  [ready false | Rest] Req _ _ -> [[ready false | Rest] [[reply Req not_opened 0]]]\n",
    "new": "",
    "invariant": "inv.ledger-balanced",
}

# Killer Tooth 2: Reservation leak on order cancellation.
# Freeing the order slot without subtracting its exposure from `Reserved` leaks reserved funds.
RESERVATION_LEAK_MUTANT = {
    "name": "reservation-leak-on-cancel",
    "old": "(ledger.release-res Reserved Side Price Rem)",
    "new": "Reserved",
    "invariant": "inv.reservations-match",
}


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
    workload = ExchangeSession(steps=12)
    traces = [sim.run(binary, workload, EXCHANGE_PROFILE, seed) for seed in range(SEEDS)]
    ends = sorted({t["end"] for t in traces})
    require(ends == ["quiescent"], f"simulation: runs ended {ends}")
    steps = sum(len(t["steps"]) for t in traces)

    # Determinism & replay
    again = [sim.run(binary, workload, EXCHANGE_PROFILE, seed) for seed in range(SEEDS)]
    require(
        [sim.dumps(t) for t in again] == [sim.dumps(t) for t in traces],
        "determinism: rerun produced different trace bytes",
    )
    for trace in traces:
        sim.replay(binary, workload, trace)
    check.effects_applied(schema, traces)

    # Shen-JIT refinement on every distinct (state, event) pair
    pairs = check.step_pairs(traces)
    count = check.refinement(schema, binary, pairs)

    # Executable Shen invariants on every step of every trace
    bad = [(n, names) for n, names in enumerate(violations(schema, traces)) if names]
    require(not bad, f"invariants violated on seeds: {bad[:5]}")

    digest = hashlib.sha256("".join(sim.digest(t) for t in traces).encode()).hexdigest()[:16]
    report(
        f"simulation + refinement: {SEEDS} seeds, {steps} steps, {count} distinct (state, event) "
        f"pairs refined against shen-jit; all 3 Shen invariants hold; sha256 {digest}"
    )
    return traces, pairs


def run_hegel_healthy(binary, report):
    workload = ExchangeSession(steps=10)
    healthy = hegel.falsify(
        binary, workload, EXCHANGE_PROFILE, cases=HEGEL_CASES, seed=HEGEL_SEED
    )
    require(
        healthy["trace"] is None,
        f"hegel: unedited spec violated {healthy['violated']}",
    )
    require(
        healthy["cases"] == HEGEL_CASES and not healthy["exhausted"],
        f"hegel: ran only {healthy['cases']} cases (exhausted={healthy['exhausted']})",
    )
    report(
        f"hegel healthy: {healthy['cases']} generated schedules "
        f"({healthy['evaluations']} distinct), all invariants hold ({healthy['seconds']:.1f}s)"
    )


def run_hegel_mutant(work, schema, clean_binary, mutant, report):
    name = mutant["name"]
    wanted = mutant["invariant"]
    source = mutate(schema.source, mutant)
    broken = build_wasm(schema, work / f"mutant_{name}", source)

    workload = ExchangeSession(steps=10)
    found = hegel.falsify(
        broken,
        workload,
        EXCHANGE_PROFILE,
        invariants=[wanted],
        cases=HEGEL_CASES,
        seed=HEGEL_SEED,
    )
    trace, first = found["trace"], found["first"]
    require(trace is not None, f"hegel {name}: no failing schedule found in {HEGEL_CASES} cases")
    require(found["failure"] == wanted, f"hegel {name}: expected {wanted}, got {found['failure']}")
    require(trace["format"] == sim.FORMAT, f"hegel {name}: not a {sim.FORMAT} trace")

    # Deterministic replay on the mutant must match byte-for-byte and still violate the invariant
    replayed = sim.replay(broken, workload, trace)
    require(sim.dumps(replayed) == sim.dumps(trace), f"hegel {name}: replay changed trace bytes")
    require(
        [wanted in names for names in violations(schema, [replayed, first])] == [True, True],
        f"hegel {name}: replayed or first trace does not violate {wanted}",
    )

    # Shrinking must have reduced the counterexample (or already found a minimal trace)
    require(
        len(trace["steps"]) <= len(first["steps"]) and found["executions"] > found["cases"],
        f"hegel {name}: shrinking did not run ({len(first['steps'])} -> {len(trace['steps'])})",
    )

    # Teeth: the mutant's counterexample MUST diverge on the unedited WASM binary
    try:
        sim.replay(clean_binary, workload, trace)
    except sim.Divergence:
        pass
    else:
        raise CheckFailure(f"hegel {name}: mutant counterexample replayed on unedited spec")

    # Teeth: refinement against unedited spec.shen MUST reject the mutant binary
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
    return trace


def run_loopback_session(packed, directory, seed, *, pre_opening_adjust=False, with_crash=True):
    cluster = Cluster(packed, directory)
    client = Client(cluster.clients[0])
    events = loopback_script(seed, pre_opening_adjust=pre_opening_adjust)
    kills = 0
    try:
        cluster.start(0)
        for idx, event in enumerate(events):
            req = event[1]
            # Exercise real kill -9 + durable disk recovery mid-session
            if with_crash and idx == 4:
                cluster.kill(0)
                kills += 1
                cluster.start(0)
            for _ in range(25):
                client.send(event)
                reply = client.wait(lambda o, r=req: o[:2] == ("reply", r), 0.4)
                if reply is not None:
                    # Wait briefly if node is still loading after restart
                    if reply[2] == "not_ready":
                        continue
                    break
            else:
                raise CheckFailure(f"loopback seed {seed}: request {event} was never answered")
    finally:
        cluster.stop()
        client.close()
    return {"data": cluster.data, "got": list(client.got), "kills": kills, "sent": len(events)}


def run_loopback_wal(work, schema, report):
    packed = bundle(schema, work / "loopback_clean")
    total_events = 0
    total_kills = 0
    for seed in range(LOOPBACK_RUNS):
        facts = run_loopback_session(packed, work / f"loop_run_{seed}", seed, with_crash=True)
        found = conform(
            schema,
            facts["data"],
            module=packed["wasm"],
            received={0: facts["got"]},
        )
        require(
            not found["violations"],
            f"loopback seed {seed}: invariants violated: {found['violations']}",
        )
        require(
            found["segments"] == facts["kills"] + 1,
            f"loopback seed {seed}: expected {facts['kills'] + 1} segments, got {found['segments']}",
        )
        total_events += found["events"]
        total_kills += facts["kills"]

    report(
        f"loopback WAL host (unedited): {LOOPBACK_RUNS} OS-process runs, "
        f"{total_events} logged events, {total_kills} kill -9 restarts; "
        f"conform.py verified refinement, causality, and all 3 Shen invariants"
    )

    # Loopback tooth: run the pre-opening-adjustment mutant as a real OS process
    mutant_source_path = work / "pre_opening_mutant.shen"
    mutant_source_path.write_text(mutate(schema.source, PRE_OPENING_MUTANT))
    mutant_packed = bundle(schema, work / "loopback_mutant", source=mutant_source_path.read_text())
    facts = run_loopback_session(
        mutant_packed,
        work / "loop_mutant_run",
        seed=0,
        pre_opening_adjust=True,
        with_crash=False,
    )

    # 1. Judged against unedited spec.shen, conform.py MUST reject with refinement failure
    try:
        conform(schema, facts["data"], module=mutant_packed["wasm"], received={0: facts["got"]})
    except CheckFailure as failure:
        require(
            str(failure).startswith("refinement"),
            f"loopback mutant: rejected for wrong reason: {failure}",
        )
    else:
        raise CheckFailure("loopback mutant: conform.py accepted mutant logs against unedited spec")

    # 2. Judged against its own mutant source, conform.py MUST flag inv.ledger-balanced
    found = conform(
        schema,
        facts["data"],
        source_file=mutant_source_path,
        module=mutant_packed["wasm"],
        received={0: facts["got"]},
    )
    violated = [name for name, _ in found["violations"]]
    require(
        "inv.ledger-balanced" in violated,
        f"loopback mutant: expected inv.ledger-balanced violation, got {violated}",
    )
    report(
        f"loopback WAL tooth [pre-opening-adjustment]: conform.py rejected mutant logs "
        f"for refinement against spec.shen AND detected {violated} against mutant source"
    )


def main(report=print):
    schema = Schema(HERE / "node.json")
    with TemporaryDirectory(prefix="scd-trading-wasm-") as tmp:
        work = Path(tmp)
        binary = build_wasm(schema, work / "spec")
        report(
            f"compiled freestanding WASM (0 imports): {binary.stats['wasm_bytes']} bytes, "
            f"ir_nodes={binary.stats['ir_nodes']}, slots={binary.stats['slots']}, "
            f"blocks={binary.stats['blocks']}, c_lines={binary.stats['c_lines']}"
        )
        run_simulation(schema, binary, report)
        run_hegel_healthy(binary, report)
        run_hegel_mutant(work, schema, binary, PRE_OPENING_MUTANT, report)
        run_hegel_mutant(work, schema, binary, RESERVATION_LEAK_MUTANT, report)
        run_loopback_wal(work, schema, report)
    report("double_entry_ledger: ok")


if __name__ == "__main__":
    main()
