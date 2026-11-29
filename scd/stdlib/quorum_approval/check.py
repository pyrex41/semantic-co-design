"""Full multi-rung verification of the Document Desk quorum-approval node on WASM.

Run: nix develop -c python3 -m scd.tests.test_quorum_approval
"""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import random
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

APPROVAL_PROFILE = sim.profile(
    budget={"crash": 2, "drop": 2, "dup": 2},
    max_steps=160,
    fault_rate=0.10,
    crash_mid_rate=0.05,
    restart_rate=0.40,
    client_rate=0.40,
)

# Killer Tooth 1: Duplicate delivery on retry-close after crash/restart.
# Disabling the already-closed guard (durable CloseDurable / DeliveredCount) lets
# retry-close emit a second [reply 0 delivered DocId], whether it arrives before the
# disk ack, after it, or after crash/restart.
DUPLICATE_DELIVERY_MUTANT = {
    "name": "duplicate-delivery-on-retry",
    "old": "(if (or CloseDurable (> DeliveredCount 0))",
    "new": "(if false",
    "invariant": "inv.terminal-single-delivery",
}

# Killer Tooth 2: Approve overrides reject.
# Checking quorum before rejection precedence allows reaching quorum to approve
# a document even when Rejects > 0.
APPROVE_OVERRIDES_REJECT_MUTANT = {
    "name": "approve-overrides-reject",
    "old": (
        "    (if (> Rejects 0)\n"
        "        rejected\n"
        "        (if (>= Approves Quorum)\n"
        "            approved\n"
        "            pending)))"
    ),
    "new": (
        "    (if (>= Approves Quorum)\n"
        "        approved\n"
        "        (if (> Rejects 0)\n"
        "            rejected\n"
        "            pending)))"
    ),
    "invariant": "inv.rejection-precedence",
}


class ApprovalWorkload(sim.Workload):
    """Deterministic simulation workload for Document Desk quorum approvals."""

    def __init__(self, steps=10, *, doc_ids=(1, 2), quorums=(1, 2)):
        self.steps = steps
        self.doc_ids = tuple(doc_ids)
        self.quorums = tuple(quorums)

    def initial(self, profile):
        # (next_request_id, remaining_actions); start request IDs at 1 so 0 is reserved for deliveries
        return (1, self.steps)

    def actions(self, world):
        _, remaining = world.client
        if remaining <= 0:
            return []
        acts = []
        for doc_id in self.doc_ids:
            for quorum in self.quorums:
                acts.append(("submit", doc_id, quorum))
            acts.append(("vote", doc_id, "approve"))
            acts.append(("vote", doc_id, "reject"))
            acts.append(("retry-close", doc_id))
        return acts

    def apply(self, world, action, draw):
        req, remaining = world.client
        tag, *fields = action
        event = (tag, req, *fields)
        world.request(0, event, draw)
        world.client = (req + 1, remaining - 1)
        return {"node": 0, "event": event}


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
    workload = ApprovalWorkload(steps=12)
    traces = [sim.run(binary, workload, APPROVAL_PROFILE, seed) for seed in range(SEEDS)]
    ends = sorted({t["end"] for t in traces})
    require(ends == ["quiescent"], f"simulation: runs ended {ends}")
    steps = sum(len(t["steps"]) for t in traces)

    # Determinism & replay
    again = [sim.run(binary, workload, APPROVAL_PROFILE, seed) for seed in range(SEEDS)]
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

    # Executable Shen invariants on every trace
    bad = [(n, names) for n, names in enumerate(violations(schema, traces)) if names]
    require(not bad, f"invariants violated on seeds: {bad[:5]}")

    digest = hashlib.sha256("".join(sim.digest(t) for t in traces).encode()).hexdigest()[:16]
    report(
        f"simulation + refinement: {SEEDS} seeds, {steps} steps, {count} distinct (state, event) "
        f"pairs refined against shen-jit; all 3 Shen invariants hold; sha256 {digest}"
    )
    return traces, pairs


def run_hegel_healthy(binary, report):
    workload = ApprovalWorkload(steps=14)
    healthy = hegel.falsify(
        binary, workload, APPROVAL_PROFILE, cases=HEGEL_CASES, seed=HEGEL_SEED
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

    workload = ApprovalWorkload(steps=14)
    found = hegel.falsify(
        broken,
        workload,
        APPROVAL_PROFILE,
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

    # Shrinking must have reduced the counterexample (or verified minimality)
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


def loopback_script(seed):
    """Generate a sequence of Document Desk events with a terminal close before crash."""
    rng = random.Random(seed)
    closing_vote = "approve" if seed % 2 == 0 else "reject"
    events = [
        ("submit", 1, 1, 1),
        ("retry-close", 2, 1),
        ("vote", 3, 1, closing_vote),
        # Crash & restart will happen after doc 1's terminal delivery is emitted
        ("retry-close", 4, 1),
        ("submit", 5, 2, 2),
        ("vote", 6, 2, rng.choice(("approve", "reject"))),
        ("vote", 7, 2, rng.choice(("approve", "reject"))),
        ("retry-close", 8, 2),
    ]
    return events


def send_and_wait(client, event, *, seed):
    req = event[1]
    for _ in range(25):
        client.send(event)
        reply = client.wait(lambda o, r=req: o[:2] == ("reply", r), 0.4)
        if reply is not None:
            if reply[2] == "not_ready":
                continue
            return reply
    raise CheckFailure(f"loopback seed {seed}: request {event} was never answered")


def run_loopback_session(packed, directory, seed):
    cluster = Cluster(packed, directory)
    client = Client(cluster.clients[0])
    events = loopback_script(seed)
    kills = 0
    try:
        cluster.start(0)
        for idx, event in enumerate(events):
            send_and_wait(client, event, seed=seed)
            # After doc 1's closing vote (idx == 2), wait for its disk-acked delivery,
            # then exercise a real kill -9 + restart before retry-close (idx == 3).
            if idx == 2:
                delivered = client.wait(lambda o: o == ("reply", 0, "delivered", 1), 2.0)
                require(
                    delivered is not None,
                    f"loopback seed {seed}: terminal delivery for doc 1 was not emitted",
                )
                cluster.kill(0)
                kills += 1
                cluster.start(0)
    finally:
        cluster.stop()
        client.close()
    return {"data": cluster.data, "got": list(client.got), "kills": kills, "sent": len(events)}


def run_loopback_wal(work, schema, report):
    packed = bundle(schema, work / "loopback_clean")
    total_events = 0
    total_kills = 0
    for seed in range(LOOPBACK_RUNS):
        facts = run_loopback_session(packed, work / f"loop_run_{seed}", seed)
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

    # Loopback tooth: run the duplicate-delivery-on-retry mutant as a real OS process
    mutant_source_path = work / "duplicate_delivery_mutant.shen"
    mutant_source_path.write_text(mutate(schema.source, DUPLICATE_DELIVERY_MUTANT))
    mutant_packed = bundle(
        schema, work / "loopback_mutant", source=mutant_source_path.read_text()
    )
    facts = run_loopback_session(mutant_packed, work / "loop_mutant_run", seed=0)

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

    # 2. Judged against its own mutant source, conform.py MUST flag inv.terminal-single-delivery
    found = conform(
        schema,
        facts["data"],
        source_file=mutant_source_path,
        module=mutant_packed["wasm"],
        received={0: facts["got"]},
    )
    violated = [name for name, _ in found["violations"]]
    require(
        "inv.terminal-single-delivery" in violated,
        f"loopback mutant: expected inv.terminal-single-delivery violation, got {violated}",
    )
    report(
        f"loopback WAL tooth [duplicate-delivery-on-retry]: conform.py rejected mutant logs "
        f"for refinement against spec.shen AND detected {violated} against mutant source"
    )


def main(report=print):
    schema = Schema(HERE / "node.json")
    with TemporaryDirectory(prefix="scd-quorum-approval-") as tmp:
        work = Path(tmp)
        binary = build_wasm(schema, work / "spec")
        report(
            f"compiled freestanding WASM (0 imports): {binary.stats['wasm_bytes']} bytes, "
            f"ir_nodes={binary.stats['ir_nodes']}, slots={binary.stats['slots']}, "
            f"blocks={binary.stats['blocks']}, c_lines={binary.stats['c_lines']}"
        )
        run_simulation(schema, binary, report)
        run_hegel_healthy(binary, report)
        run_hegel_mutant(work, schema, binary, DUPLICATE_DELIVERY_MUTANT, report)
        run_hegel_mutant(work, schema, binary, APPROVE_OVERRIDES_REJECT_MUTANT, report)
        run_loopback_wal(work, schema, report)
    report("quorum_approval: ok")


if __name__ == "__main__":
    main()
