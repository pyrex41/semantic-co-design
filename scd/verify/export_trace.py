"""Closed-loop WAL-to-sim-trace/2 exporter and deterministic local replayer.

Reconstructs a deterministic ``sim-trace/2`` trace (``seed: null``, scripted
workload) directly from real OS process WAL logs (``events.log`` and
``disk.log``), so any production or loopback failure can be replayed locally
in milliseconds via ``tool.sim.replay`` and judged by Shen invariants.
"""
from __future__ import annotations

import json
from pathlib import Path
import time

from tool import check, sim
from tool.host import conform
from tool.schema import Schema


class ScriptedWorkload(sim.Workload):
    """Replay-compatible workload driven by a recorded sequence of ``(node, event)`` requests.

    Keeps plain-data state (an integer cursor) so it works with ``sim.script``,
    ``sim.replay``, and ``check.shrink``.
    """

    def __init__(self, requests):
        self.requests = tuple((int(node), sim.freeze(event)) for node, event in requests)

    @classmethod
    def from_trace(cls, trace):
        requests = []
        for step in trace.get("steps", []):
            action = step.get("action")
            if isinstance(action, (list, tuple)) and len(action) == 3 and action[0] == "client":
                requests.append((action[1], action[2]))
        return cls(requests)

    def initial(self, profile):
        return 0

    def actions(self, world):
        # Offer all remaining requests from the cursor onward (deduplicated, in order)
        # so both exact replay and delta-shrinking stay enabled.
        seen = []
        for req in self.requests[world.client:]:
            if req not in seen:
                seen.append(req)
        return seen

    def apply(self, world, action, draw):
        node, event = action
        world.request(node, event, draw)
        for idx in range(world.client, len(self.requests)):
            if self.requests[idx] == (node, event):
                world.client = idx + 1
                break
        return {"node": node, "event": event}


def _to_schema(schema):
    return schema if isinstance(schema, Schema) else Schema(schema)


def _snapshot(up, states, disks, pending, outputs):
    return {
        "up": list(up),
        "states": [None if s is None else s for s in states],
        "disks": [[[key, *vals] for key, vals in sorted(d.items())] for d in disks],
        "pending": [[list(row) for row in q] for q in pending],
        "outputs": sim.order(outputs),
    }


def export_logs_to_trace(schema, node_dirs, *, source=None, out_path=None):
    """Export real OS process WAL directories into a replayable ``sim-trace/2`` dict.

    Reads ``events.log`` and ``disk.log`` per node via ``tool.host.conform.load``
    and reconstructs the causally interleaved step sequence. Does not require
    refinement against the unedited spec so failing mutant logs export cleanly.

    Args:
        schema: ``Schema`` instance or path to ``node.json``.
        node_dirs: Sequence of node data directories (one per node).
        source: Optional Shen source path (accepted for API symmetry; not required).
        out_path: Optional file path where the canonical JSON trace is written.

    Returns:
        Canonical ``sim-trace/2`` trace dict (``seed: None``, ``timed: False``).
    """
    schema = _to_schema(schema)
    dirs = [Path(d) for d in node_dirs]
    nodes = len(dirs)
    if nodes == 0:
        raise ValueError("export_logs_to_trace requires at least one node directory")

    logs = [conform.load(schema, node, nodes, d, {}) for node, d in enumerate(dirs)]
    interleaved = conform.interleave([conform.explain(schema, node, logs) for node in range(nodes)])
    raw_steps = interleaved["steps"]

    # Decode each node's initial state from its first boot record.
    inits = [
        list(schema.decode_state(logs[node]["records"][0]["boot"]["init"]))
        for node in range(nodes)
    ]

    has_restart = "restart" in schema.roles
    num_crashes = sum(1 for s in raw_steps if s["kind"] == "crash")
    prof = sim.profile(
        nodes=nodes,
        timed=False,
        budget={"crash": num_crashes, "drop": 0, "dup": 0, "partition": 0},
        max_steps=max(200, len(raw_steps) + 16),
    )

    role_of = lambda effect: schema.effects[effect[0]].role

    # Reconstruct simulator state alongside steps so every snapshot (`pending`,
    # `outputs`, `disks`, `states`, `up`) and every `draws` list matches
    # `tool.sim.World` byte-for-byte.
    up = [True] * nodes
    states = [list(s) for s in inits]
    disks = [{} for _ in range(nodes)]
    pending = [[] for _ in range(nodes)]
    outputs = []
    crash_budget = num_crashes

    boot_recs = {}
    non_boot_raw = []
    for raw in raw_steps:
        if raw["kind"] == "boot" and raw["node"] not in boot_recs:
            boot_recs[raw["node"]] = raw
        else:
            non_boot_raw.append(raw)

    steps = []

    # 1. Initial boot steps (matches `sim.start()` -> `world.boot()`).
    if has_restart:
        boot_records = []
        for node in range(nodes):
            raw = boot_recs.get(node)
            if raw is None:
                raise ValueError(f"node {node} has no boot step in WAL")
            pre = states[node]
            post = raw["world"]["states"][node]
            effects = raw.get("effects", [])
            applied = raw.get("applied", len(effects))
            for eff in effects[:applied]:
                r = role_of(eff)
                if r == "disk-write":
                    pending[node].append(list(eff[2:]))
                elif r == "output":
                    outputs.append(eff)
            states[node] = post
            up[node] = True
            boot_records.append({
                "kind": "boot",
                "node": node,
                "event": raw["event"],
                "pre": pre,
                "post": post,
                "effects": effects,
                "applied": applied,
            })
        snap = _snapshot(up, states, disks, pending, outputs)
        for idx, rec in enumerate(boot_records):
            steps.append({
                "i": idx,
                "t": 0,
                "action": ["boot"],
                "draws": [],
                **rec,
                "world": snap,
            })

    # 2. All subsequent causally ordered steps.
    for raw in non_boot_raw:
        kind = raw["kind"]
        node = raw["node"]
        idx = len(steps)

        if kind == "client":
            event = raw["event"]
            rec = {
                "i": idx,
                "t": 0,
                "action": ["client", node, event],
                "draws": [],
                "kind": "client",
                "node": node,
                "event": event,
                "world": _snapshot(up, states, disks, pending, outputs),
            }
            steps.append(rec)

        elif kind in ("deliver", "local"):
            event = raw["event"]
            pre = states[node]
            post = raw["world"]["states"][node]
            effects = raw.get("effects", [])
            applied = raw.get("applied", len(effects))
            draws = [0] if (crash_budget > 0 and effects) else []
            for eff in effects[:applied]:
                r = role_of(eff)
                if r == "disk-write":
                    pending[node].append(list(eff[2:]))
                elif r == "output":
                    outputs.append(eff)
            states[node] = post
            up[node] = True
            steps.append({
                "i": idx,
                "t": 0,
                "action": [kind, node, event],
                "draws": draws,
                "kind": kind,
                "node": node,
                "event": event,
                "pre": pre,
                "post": post,
                "effects": effects,
                "applied": applied,
                "world": _snapshot(up, states, disks, pending, outputs),
            })

        elif kind == "sync":
            row = raw["event"]
            if pending[node]:
                pending[node].pop(0)
            disks[node][row[0]] = list(row[1:])
            steps.append({
                "i": idx,
                "t": 0,
                "action": ["sync", node],
                "draws": [],
                "kind": "sync",
                "node": node,
                "event": row,
                "world": _snapshot(up, states, disks, pending, outputs),
            })

        elif kind == "crash":
            persisted = raw.get("persisted", 0)
            lost_writes = raw.get("lost_writes", 0)
            draws = [persisted] if pending[node] else []
            for row in pending[node][:persisted]:
                disks[node][row[0]] = list(row[1:])
            pending[node].clear()
            crash_budget -= 1
            up[node] = False
            states[node] = None
            steps.append({
                "i": idx,
                "t": 0,
                "action": ["crash", node],
                "draws": draws,
                "kind": "crash",
                "node": node,
                "crashed": True,
                "persisted": persisted,
                "lost_writes": lost_writes,
                "world": _snapshot(up, states, disks, pending, outputs),
            })

        elif kind == "restart":
            up[node] = True
            states[node] = list(inits[node])
            if has_restart:
                pre = states[node]
                post = raw["world"]["states"][node]
                effects = raw.get("effects", [])
                applied = raw.get("applied", len(effects))
                draws = [0] if (crash_budget > 0 and effects) else []
                for eff in effects[:applied]:
                    r = role_of(eff)
                    if r == "disk-write":
                        pending[node].append(list(eff[2:]))
                    elif r == "output":
                        outputs.append(eff)
                states[node] = post
                steps.append({
                    "i": idx,
                    "t": 0,
                    "action": ["restart", node],
                    "draws": draws,
                    "kind": "restart",
                    "node": node,
                    "event": raw["event"],
                    "pre": pre,
                    "post": post,
                    "effects": effects,
                    "applied": applied,
                    "world": _snapshot(up, states, disks, pending, outputs),
                })
            else:
                steps.append({
                    "i": idx,
                    "t": 0,
                    "action": ["restart", node],
                    "draws": [],
                    "kind": "restart",
                    "node": node,
                    "world": _snapshot(up, states, disks, pending, outputs),
                })

        else:
            raise ValueError(f"unsupported WAL step kind: {kind!r}")

    # `conform.explain` ends every node with a crash, so at least one node is down
    # (restart enabled) or outputs remain undelivered -> trace ends "open".
    end = "open" if (any(not u for u in up) or outputs or any(pending)) else "quiescent"
    trace = json.loads(sim.dumps({
        "format": sim.FORMAT,
        "schema": schema.name,
        "seed": None,
        "profile": prof,
        "steps": steps,
        "end": end,
    }))

    if out_path is not None:
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(sim.dumps(trace))

    return trace


def replay_exported_trace(native, trace, *, invariants=None):
    """Deterministically replay an exported ``sim-trace/2`` trace locally.

    Args:
        native: Compiled native (``tool.compile.Compiled``) or WASM (``tool.wasm.Wasm``) step.
        trace: ``sim-trace/2`` trace dict (or path to JSON file).
        invariants: ``None`` to run all declared schema invariants, ``False`` to skip,
            or a sequence of invariant names to check.

    Returns:
        Dict with keys ``trace``, ``violations``, ``ok``, and ``elapsed_ms``.
    """
    if isinstance(trace, (str, Path)):
        trace = json.loads(Path(trace).read_text())

    workload = ScriptedWorkload.from_trace(trace)
    t0 = time.perf_counter()
    replayed = sim.replay(native, workload, trace)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    schema = native.schema
    violations = []
    if invariants is not False and schema.invariants:
        if invariants is None:
            violations = check.invariants(schema, [replayed])[0]
        else:
            wanted = set(invariants)
            state_invs = [n for n in schema.invariants.get("state", []) if n in wanted]
            trace_invs = [n for n in schema.invariants.get("trace", []) if n in wanted]
            unknown = wanted - set(state_invs) - set(trace_invs)
            if unknown:
                raise ValueError(f"unknown invariants for {schema.name}: {sorted(unknown)}")
            violations = check.invariants(schema, [replayed], state=state_invs, trace=trace_invs)[0]

    return {
        "trace": replayed,
        "violations": violations,
        "ok": len(violations) == 0,
        "elapsed_ms": elapsed_ms,
    }
