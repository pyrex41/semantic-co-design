"""Built-in Clock capability (`clock-read`, `clock`).

Semantics match `tool/sim/__init__.py` (immediate local clock reading) and
`tool/host/conform.py` (clock readings are monotonic within each boot segment,
reset across boot boundaries, match the issuing `clock-read` token, and are
at-most-once per cause).
"""
from __future__ import annotations

import json
from typing import Any

from scd.roles.protocol import (
    CausalityError,
    ConformContext,
    RoleSpec,
    Segment,
    WorldEvent,
)


def _order(values: Any) -> list[Any]:
    return sorted(values, key=lambda v: json.dumps(v))


def _is_int_pair(value: Any) -> bool:
    return (
        isinstance(value, (list, tuple))
        and len(value) == 2
        and type(value[0]) is int
        and type(value[1]) is int
    )


class ClockCapability:
    """Monotonic per-segment clock reading capability."""

    name: str = "clock"
    event_roles: dict[str, RoleSpec] = {
        "clock": RoleSpec(
            name="clock",
            direction="event",
            leading_fields=("num", "num"),
            description="Clock reading result: (token, time)",
            unique_event=True,
        ),
    }
    effect_roles: dict[str, RoleSpec] = {
        "clock-read": RoleSpec(
            name="clock-read",
            direction="effect",
            leading_fields=("num",),
            description="Read monotonic clock: (token,)",
        ),
    }

    def init_sim(self, world: Any, config: dict[str, Any]) -> dict[str, Any]:
        if not hasattr(world, "clock"):
            world.clock = 0
        if not hasattr(world, "local"):
            world.local = []
        return {"clock": world.clock}

    def sim_effect(self, world: Any, node: int, effect: tuple[Any, ...], draw: Any) -> None:
        _, token = effect[:2]
        clock_tag = world.schema.roles["clock"].tag
        world.local.append((*world.stamp(0), node, (clock_tag, token, world.clock)))

    def sim_enabled(self, world: Any) -> list[tuple[Any, ...]]:
        roles = getattr(getattr(world, "schema", None), "roles", {})
        if "clock" not in roles:
            return []
        clock_tag = roles["clock"].tag
        return [
            ("local", node, event)
            for node, event in _order({i[2:] for i in world.local})
            if event[0] == clock_tag
        ]

    def sim_apply(
        self, world: Any, action: tuple[Any, ...], draw: Any
    ) -> dict[str, Any] | None:
        roles = getattr(getattr(world, "schema", None), "roles", {})
        if action[0] != "local" or "clock" not in roles:
            return None
        _, node, event = action
        if event[0] != roles["clock"].tag:
            return None
        world.take(world.local, (node, event))
        rec: dict[str, Any] = {"kind": "local", "node": node, "event": event}
        if not world.up[node]:
            rec["kind"] = "lost"
        else:
            world.step(node, event, draw, rec)
        return rec

    def check_causality(self, judge: ConformContext, segments: list[Segment]) -> None:
        for seg in segments:
            node = seg.node
            clock = 0  # monotonic clock resets across boot boundaries
            used: set[tuple[Any, ...]] = set()

            for record in seg.records:
                seq = record["seq"]
                where = f"causality: node {node} record {seq}"
                event = record["event"]
                role = judge.event_role(event[0])
                if role != "clock":
                    continue

                cause = record.get("cause")
                if not _is_int_pair(cause):
                    raise CausalityError(f"{where}: {event} has no valid clock-read cause")
                once = (role, cause[0], cause[1])
                if once in used:
                    raise CausalityError(f"{where}: a second event from one cause")
                used.add(once)

                at = (cause[0], cause[1])
                made = judge.effect_at(node, at[0], at[1])
                if (
                    not (seg.boot_seq <= at[0] < seq)
                    or made is None
                    or judge.effect_role(made[0]) != "clock-read"
                ):
                    raise CausalityError(
                        f"{where}: {event} is not caused by a clock-read of this segment"
                    )
                if made[1] != event[1]:
                    raise CausalityError(
                        f"{where}: clock token {event[1]} does not match clock-read {made[1]}"
                    )
                if event[2] < clock:
                    raise CausalityError(
                        f"{where}: the clock went back ({event[2]} < {clock})"
                    )
                clock = event[2]

    def project_world(
        self, judge: ConformContext, segments: list[Segment]
    ) -> list[WorldEvent]:
        events: list[WorldEvent] = []
        for seg in segments:
            for record in seg.records:
                event = record["event"]
                if judge.event_role(event[0]) == "clock":
                    events.append(
                        WorldEvent(kind="local", node=seg.node, seq=record["seq"], event=event)
                    )
        return events
