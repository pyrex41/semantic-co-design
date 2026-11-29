"""Built-in Disk capability (`disk-write`, `disk-read`, `disk-ack`, `disk-read-result`).

Semantics match `tool/sim/__init__.py` (in-order disk worker, prefix durability on crash)
and `tool/host/conform.py` (durable rows backed by writes, in-order acks/reads, reads see
latest prior durable write, prefix durability per segment).
"""
from __future__ import annotations

from typing import Any

from scd.roles.protocol import (
    CausalityError,
    ConformContext,
    RoleSpec,
    Segment,
    WorldEvent,
)


def _is_int_pair(value: Any) -> bool:
    return (
        isinstance(value, (list, tuple))
        and len(value) == 2
        and type(value[0]) is int
        and type(value[1]) is int
    )


class DiskCapability:
    """Durable per-node key-value log with ordered async writes and reads."""

    name: str = "disk"
    event_roles: dict[str, RoleSpec] = {
        "disk-ack": RoleSpec(
            name="disk-ack",
            direction="event",
            leading_fields=("num",),
            description="Durable write acknowledgement: (token,)",
            unique_event=True,
        ),
        "disk-read-result": RoleSpec(
            name="disk-read-result",
            direction="event",
            leading_fields=("num", "num", "num"),
            description="Disk read completion: (token, key, found, *vals)",
            unique_event=True,
        ),
    }
    effect_roles: dict[str, RoleSpec] = {
        "disk-write": RoleSpec(
            name="disk-write",
            direction="effect",
            leading_fields=("num", "num"),
            description="Asynchronous durable write: (token, key, *vals)",
        ),
        "disk-read": RoleSpec(
            name="disk-read",
            direction="effect",
            leading_fields=("num", "num"),
            description="Asynchronous disk read: (token, key)",
        ),
    }

    def init_sim(self, world: Any, config: dict[str, Any]) -> dict[str, Any]:
        if not hasattr(world, "disk"):
            world.disk = [{} for _ in range(world.n)]
        if not hasattr(world, "writes"):
            world.writes = [[] for _ in range(world.n)]
        return {"disk": world.disk, "writes": world.writes}

    def sim_effect(self, world: Any, node: int, effect: tuple[Any, ...], draw: Any) -> None:
        tag, *fields = effect
        role = world.schema.effects[tag].role
        if role == "disk-write":
            token, key, *vals = fields
            world.writes[node].append(
                (*world.stamp(world.wait("disk", draw)), token, key, tuple(vals))
            )
        elif role == "disk-read":
            token, key = fields
            result = world.schema.roles["disk-read-result"]
            row = world.disk[node].get(key)
            vals = world.schema.default(result.fields[3:]) if row is None else row
            world.local.append(
                (
                    *world.stamp(world.wait("disk", draw)),
                    node,
                    (result.tag, token, key, int(row is not None), *vals),
                )
            )

    def sim_enabled(self, world: Any) -> list[tuple[Any, ...]]:
        return [("sync", node) for node in range(world.n) if world.writes[node]]

    def sim_apply(
        self, world: Any, action: tuple[Any, ...], draw: Any
    ) -> dict[str, Any] | None:
        if action[0] != "sync":
            return None
        node = action[1]
        at, _, token, key, vals = world.writes[node].pop(world.next_write(node))
        world.clock = max(world.clock, at)
        world.disk[node][key] = vals
        rec: dict[str, Any] = {"kind": "sync", "node": node, "event": (key, *vals)}
        if "disk-ack" in world.schema.roles:
            world.local.append(
                (*world.stamp(0), node, (world.schema.roles["disk-ack"].tag, token))
            )
        return rec

    def check_causality(self, judge: ConformContext, segments: list[Segment]) -> None:
        # Group segments by node in log order
        by_node: dict[int, list[Segment]] = {n: [] for n in range(judge.nodes)}
        for seg in segments:
            by_node.setdefault(seg.node, []).append(seg)

        for node in range(judge.nodes):
            rows = judge.durable_rows(node)
            durable: dict[tuple[int, int], list[Any]] = {}
            for row in rows:
                if not (isinstance(row, (list, tuple)) and len(row) > 2 and _is_int_pair(row[:2])):
                    raise CausalityError(
                        f"causality: node {node}: malformed durable row {row!r}"
                    )
                at = (row[0], row[1])
                if at in durable:
                    raise CausalityError(
                        f"causality: node {node}: duplicate durable row at {at}"
                    )
                durable[at] = list(row[2:])

            if list(durable) != sorted(durable):
                raise CausalityError(f"causality: node {node}: durable rows are out of order")

            for at, row_vals in durable.items():
                eff = judge.effect_at(node, at[0], at[1])
                if (
                    eff is None
                    or judge.effect_role(eff[0]) != "disk-write"
                    or list(eff[2:]) != row_vals
                ):
                    raise CausalityError(
                        f"causality: node {node}: durable row {row_vals} is not a write "
                        f"the log holds at {at}"
                    )

            used: set[tuple[Any, ...]] = set()
            has_ack = judge.has_event_role("disk-ack")

            for seg in by_node.get(node, []):
                issued: list[tuple[int, int]] = []
                waiting: list[tuple[int, int]] = []

                for record in seg.records:
                    seq = record["seq"]
                    where = f"causality: node {node} record {seq}"
                    event = record["event"]
                    cause = record.get("cause")
                    role = judge.event_role(event[0])

                    if role in ("disk-ack", "disk-read-result"):
                        if not _is_int_pair(cause):
                            raise CausalityError(f"{where}: {event} has no valid disk cause")
                        once = (role, cause[0], cause[1])
                        if once in used:
                            raise CausalityError(f"{where}: a second event from one cause")
                        used.add(once)

                        at = (cause[0], cause[1])
                        made = judge.effect_at(node, at[0], at[1])
                        expected = "disk-write" if role == "disk-ack" else "disk-read"
                        if (
                            not (seg.boot_seq <= at[0] < seq)
                            or made is None
                            or judge.effect_role(made[0]) != expected
                        ):
                            raise CausalityError(
                                f"{where}: {event} is not caused by a {expected} of this segment"
                            )

                        if not all(place in durable for place in issued if place < at):
                            raise CausalityError(
                                f"{where}: {event} was served and a write issued before it "
                                f"is not durable"
                            )

                        if not waiting or waiting[0] != at:
                            raise CausalityError(
                                f"{where}: {event} answers the disk effect at {at} out of order: "
                                f"the next answer due is for {waiting[0] if waiting else 'nothing'}"
                            )
                        waiting.pop(0)

                        if role == "disk-ack":
                            if made[1] != event[1] or at not in durable:
                                raise CausalityError(
                                    f"{where}: acknowledges a write that is not durable"
                                )
                        else:
                            # disk-read-result sees every durable write issued before `at`
                            found = [
                                row
                                for place, row in durable.items()
                                if place < at and row[0] == made[2]
                            ]
                            vals = (
                                found[-1][1:]
                                if found
                                else judge.default_event_fields(event[0], 3)
                            )
                            expected_fields = [*made[1:], int(bool(found)), *vals]
                            if list(event[1:]) != expected_fields:
                                raise CausalityError(
                                    f"{where}: {event} is not what the durable file held"
                                )

                    for k, eff in enumerate(record.get("effects", [])):
                        erole = judge.effect_role(eff[0])
                        if erole == "disk-write":
                            issued.append((seq, k))
                            if has_ack:
                                waiting.append((seq, k))
                        elif erole == "disk-read":
                            waiting.append((seq, k))

                # At segment end (crash or EOF), durable writes of the segment must be a prefix
                kept = [at in durable for at in issued]
                if kept != sorted(kept, reverse=True):
                    raise CausalityError(
                        f"causality: node {node}: a write of the segment at record {seg.boot_seq} "
                        f"is not durable and a later write of that segment is"
                    )

    def project_world(
        self, judge: ConformContext, segments: list[Segment]
    ) -> list[WorldEvent]:
        events: list[WorldEvent] = []
        by_node: dict[int, list[Segment]] = {n: [] for n in range(judge.nodes)}
        for seg in segments:
            by_node.setdefault(seg.node, []).append(seg)

        for node in range(judge.nodes):
            durable = {(row[0], row[1]): list(row[2:]) for row in judge.durable_rows(node)}
            for seg in by_node.get(node, []):
                unsynced: dict[tuple[int, int], list[Any]] = {}
                for record in seg.records:
                    seq = record["seq"]
                    event = record["event"]
                    cause = record.get("cause")
                    role = judge.event_role(event[0])

                    if role in ("disk-ack", "disk-read-result") and _is_int_pair(cause):
                        at = (cause[0], cause[1])
                        for place in sorted(p for p in unsynced if p < at):
                            row = unsynced.pop(place)
                            events.append(
                                WorldEvent(
                                    kind="sync",
                                    node=node,
                                    seq=seq,
                                    event=row,
                                    data={"rows": [row]},
                                )
                            )
                        if role == "disk-ack" and at in unsynced:
                            row = unsynced.pop(at)
                            events.append(
                                WorldEvent(
                                    kind="sync",
                                    node=node,
                                    seq=seq,
                                    event=row,
                                    data={"rows": [row]},
                                )
                            )

                    for k, eff in enumerate(record.get("effects", [])):
                        if judge.effect_role(eff[0]) == "disk-write":
                            unsynced[(seq, k)] = list(eff[2:])

                kept = [unsynced[at] for at in sorted(unsynced) if at in durable]
                events.append(
                    WorldEvent(
                        kind="crash",
                        node=node,
                        data={
                            "crashed": True,
                            "rows": kept,
                            "persisted": len(kept),
                            "lost_writes": len(unsynced) - len(kept),
                        },
                    )
                )
        return events
