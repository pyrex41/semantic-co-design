"""Built-in Output / External Lifecycle capability (`request`, `restart`, `output`).

Semantics match `tool/sim/__init__.py` (client outputs, requests, and restarts) and
`tool/host/conform.py` (requests and restarts carry no cause; client-received outputs
are bounded by the outputs emitted in that node's WAL log).
"""
from __future__ import annotations

from collections import Counter
import json
from typing import Any

from scd.roles.protocol import (
    CausalityError,
    ConformContext,
    RoleSpec,
    Segment,
    WorldEvent,
    freeze_value,
)


def _order(values: Any) -> list[Any]:
    return sorted(values, key=lambda v: json.dumps(v))


class OutputCapability:
    """External client boundary and node boot/restart lifecycle capability."""

    name: str = "output"
    event_roles: dict[str, RoleSpec] = {
        "request": RoleSpec(
            name="request",
            direction="event",
            leading_fields=(),
            description="External client request",
        ),
        "restart": RoleSpec(
            name="restart",
            direction="event",
            leading_fields=(),
            description="Node boot / restart notification",
            unique_event=True,
        ),
    }
    effect_roles: dict[str, RoleSpec] = {
        "output": RoleSpec(
            name="output",
            direction="effect",
            leading_fields=(),
            description="External client output",
        ),
    }

    def init_sim(self, world: Any, config: dict[str, Any]) -> dict[str, Any]:
        if not hasattr(world, "outs"):
            world.outs = []
        if not hasattr(world, "got"):
            world.got = set()
        return {"outs": world.outs, "got": world.got}

    def sim_effect(self, world: Any, node: int, effect: tuple[Any, ...], draw: Any) -> None:
        world.outs.append((*world.stamp(world.wait("net", draw)), effect))

    def sim_enabled(self, world: Any) -> list[tuple[Any, ...]]:
        outs = _order({o[2] for o in world.outs})
        budget = getattr(world, "budget", {})
        up = getattr(world, "up", [True] * world.n)
        acts: list[tuple[Any, ...]] = [("output", payload) for payload in outs]
        for fault in ("drop", "dup"):
            if budget.get(fault, 0) > 0:
                acts += [(fault, "out", payload) for payload in outs]
        acts += [("restart", node) for node in range(world.n) if not up[node]]
        return acts

    def sim_apply(
        self, world: Any, action: tuple[Any, ...], draw: Any
    ) -> dict[str, Any] | None:
        kind = action[0]
        if kind == "output":
            world.take(world.outs, (action[1],))
            world.got.add(action[1])
            rec: dict[str, Any] = {"kind": "output", "event": action[1]}
            rec.update(world.workload.deliver(world, action[1], draw))
            return rec
        if kind in ("drop", "dup") and len(action) >= 3 and action[1] == "out":
            world.budget[kind] -= 1
            content = action[2:]
            item = world.take(world.outs, content, happens=False)
            rec = {"kind": kind, "event": content[-1]}
            if kind == "drop":
                world.dropped.add(content[-1])
            else:
                world.outs.append(item)
                world.outs.append((*world.stamp(world.wait("net", draw)), *content))
            return rec
        if kind == "restart":
            node = action[1]
            world.up[node], world.state[node] = True, world.inits[node]
            rec = {"kind": "restart", "node": node}
            if "restart" in world.schema.roles:
                rec["event"] = (world.schema.roles["restart"].tag,)
                world.step(node, rec["event"], draw, rec)
            return rec
        return None

    def check_causality(self, judge: ConformContext, segments: list[Segment]) -> None:
        emitted_per_node: dict[int, Counter[Any]] = {n: Counter() for n in range(judge.nodes)}

        for seg in segments:
            node = seg.node
            emitted = emitted_per_node.setdefault(node, Counter())
            for record in seg.records:
                seq = record["seq"]
                where = f"causality: node {node} record {seq}"
                event = record["event"]
                role = judge.event_role(event[0])

                if role in ("request", "restart"):
                    if record.get("cause") is not None:
                        raise CausalityError(f"{where}: a {role} has no cause")

                for eff in record.get("effects", []):
                    if judge.effect_role(eff[0]) == "output":
                        emitted[freeze_value(eff)] += 1

        for node, outputs in judge.received.items():
            logged = emitted_per_node.get(node, Counter())
            try:
                got = Counter(freeze_value(o) for o in outputs)
            except TypeError:
                raise CausalityError(
                    f"causality: what a client of node {node} received is malformed"
                ) from None
            for output, times in got.items():
                if output not in logged:
                    raise CausalityError(
                        f"causality: a client received {output}, which the log of node "
                        f"{node} does not hold"
                    )
                if times > logged[output]:
                    raise CausalityError(
                        f"causality: a client received {output} {times} times and the log of "
                        f"node {node} holds it {logged[output]} times"
                    )

    def project_world(
        self, judge: ConformContext, segments: list[Segment]
    ) -> list[WorldEvent]:
        events: list[WorldEvent] = []
        for seg in segments:
            for record in seg.records:
                event = record["event"]
                role = judge.event_role(event[0])
                if role == "request":
                    events.append(WorldEvent(kind="client", node=seg.node, event=event))
                    events.append(
                        WorldEvent(kind="deliver", node=seg.node, seq=record["seq"], event=event)
                    )
                elif role == "restart":
                    kind = "boot" if seg.boot_seq == 0 else "restart"
                    events.append(
                        WorldEvent(kind=kind, node=seg.node, seq=record["seq"], event=event)
                    )
        return events
