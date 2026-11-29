"""Built-in Network capability (`send`, `recv`).

Semantics match `tool/sim/__init__.py` (async point-to-point network with optional
drop, dup, symmetric partition, and oneway cuts) and `tool/host/conform.py` (every
`recv` is caused by a matching `send`, at-most-once per cause, and cross-node
send-before-recv acyclicity).
"""
from __future__ import annotations

from collections import deque
import json
from typing import Any

from scd.core.schema import expand
from scd.roles.protocol import (
    CapabilityError,
    CausalityError,
    ConformContext,
    RoleSpec,
    Segment,
    WorldEvent,
)


def _order(values: Any) -> list[Any]:
    return sorted(values, key=lambda v: json.dumps(v))


def _is_net_cause(value: Any, nodes: int) -> bool:
    return (
        isinstance(value, (list, tuple))
        and len(value) == 3
        and all(type(x) is int for x in value)
        and 0 <= value[0] < nodes
    )


class NetCapability:
    """Asynchronous inter-node message passing capability."""

    name: str = "net"
    event_roles: dict[str, RoleSpec] = {
        "recv": RoleSpec(
            name="recv",
            direction="event",
            leading_fields=("num",),
            description="Network message delivery: (src, *payload)",
        ),
    }
    effect_roles: dict[str, RoleSpec] = {
        "send": RoleSpec(
            name="send",
            direction="effect",
            leading_fields=("num",),
            description="Network message send: (dest, *payload)",
        ),
    }

    def validate_manifest(self, manifest: dict[str, Any]) -> None:
        events = manifest.get("events", {})
        effects = manifest.get("effects", {})
        for tag, spec in effects.items():
            if spec.get("role") != "send":
                continue
            deliver = spec.get("deliver")
            if deliver not in events or events[deliver].get("role") != "recv":
                raise CapabilityError(
                    f"{tag}: send effect 'deliver' must name a 'recv' event, got {deliver!r}"
                )
            send_fields = [expand(f) for f in spec.get("fields", [])]
            recv_fields = [expand(f) for f in events[deliver].get("fields", [])]
            if send_fields != recv_fields:
                raise CapabilityError(
                    f"{tag}: send fields {send_fields} do not match recv event "
                    f"{deliver!r} fields {recv_fields}"
                )

    def init_sim(self, world: Any, config: dict[str, Any]) -> dict[str, Any]:
        if not hasattr(world, "net"):
            world.net = []
        if not hasattr(world, "blocked"):
            world.blocked = set()
        if not hasattr(world, "dropped"):
            world.dropped = set()
        return {"net": world.net, "blocked": world.blocked}

    def sim_effect(self, world: Any, node: int, effect: tuple[Any, ...], draw: Any) -> None:
        tag, dest, *payload = effect
        if not (type(dest) is int and 0 <= dest < world.n):
            raise ValueError(f"node {node} sends to {dest}, which is not a node")
        if (node, dest) not in world.blocked:
            deliver_tag = world.schema.effects[tag].deliver
            world.net.append(
                (*world.stamp(world.wait("net", draw)), dest, (deliver_tag, node, *payload))
            )

    def sim_enabled(self, world: Any) -> list[tuple[Any, ...]]:
        net = _order({i[2:] for i in world.net})
        budget = getattr(world, "budget", {})
        acts: list[tuple[Any, ...]] = [("deliver", node, event) for node, event in net]
        for fault in ("drop", "dup"):
            if budget.get(fault, 0) > 0:
                acts += [(fault, "net", node, event) for node, event in net]
        if getattr(world, "timed", False) and world.n > 1:
            if world.blocked:
                acts.append(("heal",))
            elif budget.get("partition", 0) > 0:
                acts += [("partition", mask) for mask in range(1, 2 ** (world.n - 1))]
            if not world.blocked and budget.get("oneway", 0) > 0:
                acts += [
                    ("oneway", node, way) for node in range(world.n) for way in ("in", "out")
                ]
        return acts

    def sim_apply(
        self, world: Any, action: tuple[Any, ...], draw: Any
    ) -> dict[str, Any] | None:
        kind = action[0]
        if kind == "deliver":
            _, node, event = action
            world.take(world.net, (node, event))
            rec: dict[str, Any] = {"kind": "deliver", "node": node, "event": event}
            if not world.up[node]:
                rec["kind"] = "lost"
            else:
                world.step(node, event, draw, rec)
            return rec
        if kind in ("drop", "dup") and len(action) >= 3 and action[1] == "net":
            world.budget[kind] -= 1
            content = action[2:]
            item = world.take(world.net, content, happens=False)
            rec = {"kind": kind, "event": content[-1]}
            if kind == "drop":
                world.dropped.add(content[-1])
            else:
                world.net.append(item)
                world.net.append((*world.stamp(world.wait("net", draw)), *content))
            return rec
        if kind == "partition":
            world.budget["partition"] -= 1
            side = {n for n in range(world.n) if action[1] >> n & 1}
            world.blocked = {
                (a, b) for a in range(world.n) for b in range(world.n) if (a in side) != (b in side)
            }
            return {"kind": "partition"}
        if kind == "oneway":
            world.budget["oneway"] -= 1
            _, node, way = action
            world.blocked = {
                (other, node) if way == "in" else (node, other)
                for other in range(world.n)
                if other != node
            }
            return {"kind": "oneway"}
        if kind == "heal":
            world.blocked = set()
            return {"kind": "heal"}
        return None

    def check_causality(self, judge: ConformContext, segments: list[Segment]) -> None:
        used_per_node: dict[int, set[tuple[Any, ...]]] = {}
        # Build causal graph over (node, seq) vertices:
        # 1. Program order within each node
        # 2. Send -> Recv edges across (or within) nodes
        vertices: set[tuple[int, int]] = set()
        adj: dict[tuple[int, int], list[tuple[int, int]]] = {}
        indeg: dict[tuple[int, int], int] = {}

        def _add_vertex(v: tuple[int, int]) -> None:
            if v not in vertices:
                vertices.add(v)
                adj[v] = []
                indeg[v] = 0

        def _add_edge(u: tuple[int, int], v: tuple[int, int]) -> None:
            _add_vertex(u)
            _add_vertex(v)
            adj[u].append(v)
            indeg[v] += 1

        # Program order per node
        prev_seq: dict[int, int] = {}
        for seg in segments:
            node = seg.node
            used = used_per_node.setdefault(node, set())
            for record in seg.records:
                seq = record["seq"]
                v = (node, seq)
                _add_vertex(v)
                if node in prev_seq:
                    _add_edge((node, prev_seq[node]), v)
                prev_seq[node] = seq

                event = record["event"]
                role = judge.event_role(event[0])
                if role != "recv":
                    continue

                where = f"causality: node {node} record {seq}"
                cause = record.get("cause")
                if not _is_net_cause(cause, judge.nodes):
                    raise CausalityError(f"{where}: a message needs the send that caused it")

                once = (role, cause[0], cause[1], cause[2])
                if once in used:
                    raise CausalityError(f"{where}: a second event from one cause")
                used.add(once)

                src, src_seq, src_k = cause[0], cause[1], cause[2]
                sent = judge.effect_at(src, src_seq, src_k)
                if (
                    sent is None
                    or judge.effect_role(sent[0]) != "send"
                    or judge.effect_deliver(sent[0]) != event[0]
                    or sent[1] != node
                    or list(event[1:]) != [src, *sent[2:]]
                ):
                    raise CausalityError(
                        f"{where}: {event} is not what node {src} sent at {(src_seq, src_k)}"
                    )

                if src == node and not (src_seq < seq):
                    raise CausalityError(
                        f"{where}: self-send at {(src_seq, src_k)} does not precede recv"
                    )

                _add_edge((src, src_seq), (node, seq))

        # Verify causal acyclicity (every message can be ordered after its send)
        q = deque(v for v, deg in indeg.items() if deg == 0)
        visited = 0
        while q:
            u = q.popleft()
            visited += 1
            for w in adj[u]:
                indeg[w] -= 1
                if indeg[w] == 0:
                    q.append(w)
        if visited != len(vertices):
            raise CausalityError("causality: messages are received before they are sent")

    def project_world(
        self, judge: ConformContext, segments: list[Segment]
    ) -> list[WorldEvent]:
        events: list[WorldEvent] = []
        for seg in segments:
            for record in seg.records:
                event = record["event"]
                if judge.event_role(event[0]) == "recv":
                    cause = record["cause"]
                    events.append(
                        WorldEvent(
                            kind="deliver",
                            node=seg.node,
                            seq=record["seq"],
                            event=event,
                            data={"needs": (cause[0], cause[1])},
                        )
                    )
        return events
