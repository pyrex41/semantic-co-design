"""Built-in Timer capability (`timer-set`, `timer-cancel`, `timer`).

Semantics match `tool/sim/__init__.py` (per-node armed timers cleared on crash/cancel/reset)
and `tool/host/conform.py` (timer-set precedes firing in the same segment, timer is not
cancelled or superseded, and at-most-once per cause).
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


class TimerCapability:
    """Per-node cancellable timers that do not survive process crashes."""

    name: str = "timer"
    event_roles: dict[str, RoleSpec] = {
        "timer": RoleSpec(
            name="timer",
            direction="event",
            leading_fields=("num",),
            description="Timer firing: (timer_id,)",
            unique_event=True,
        ),
    }
    effect_roles: dict[str, RoleSpec] = {
        "timer-set": RoleSpec(
            name="timer-set",
            direction="effect",
            leading_fields=("num", "num"),
            description="Arm or reset a timer: (timer_id, delay)",
        ),
        "timer-cancel": RoleSpec(
            name="timer-cancel",
            direction="effect",
            leading_fields=("num",),
            description="Cancel an armed timer: (timer_id,)",
        ),
    }

    def init_sim(self, world: Any, config: dict[str, Any]) -> dict[str, Any]:
        if not hasattr(world, "local"):
            world.local = []
        return {"local": world.local}

    def sim_effect(self, world: Any, node: int, effect: tuple[Any, ...], draw: Any) -> None:
        tag, *fields = effect
        role = world.schema.effects[tag].role
        timer_tag = world.schema.roles["timer"].tag
        world.local = [i for i in world.local if i[2:] != (node, (timer_tag, fields[0]))]
        if role == "timer-set":
            delay = world.timer_delay(node, fields[1], draw)
            world.local.append((*world.stamp(delay), node, (timer_tag, fields[0])))

    def sim_enabled(self, world: Any) -> list[tuple[Any, ...]]:
        roles = getattr(getattr(world, "schema", None), "roles", {})
        if "timer" not in roles:
            return []
        timer_tag = roles["timer"].tag
        return [
            ("local", node, event)
            for node, event in _order({i[2:] for i in world.local})
            if event[0] == timer_tag and not world.spent_timer(event)
        ]

    def sim_apply(
        self, world: Any, action: tuple[Any, ...], draw: Any
    ) -> dict[str, Any] | None:
        roles = getattr(getattr(world, "schema", None), "roles", {})
        if action[0] != "local" or "timer" not in roles:
            return None
        _, node, event = action
        if event[0] != roles["timer"].tag:
            return None
        world.take(world.local, (node, event))
        if "timer" in world.budget:
            world.budget["timer"] -= 1
        rec: dict[str, Any] = {"kind": "local", "node": node, "event": event}
        if not world.up[node]:
            rec["kind"] = "lost"
        else:
            world.step(node, event, draw, rec)
        return rec

    def check_causality(self, judge: ConformContext, segments: list[Segment]) -> None:
        for seg in segments:
            node = seg.node
            armed: dict[Any, tuple[int, int]] = {}
            used: set[tuple[Any, ...]] = set()

            for record in seg.records:
                seq = record["seq"]
                where = f"causality: node {node} record {seq}"
                event = record["event"]
                cause = record.get("cause")
                role = judge.event_role(event[0])

                if role == "timer":
                    if not _is_int_pair(cause):
                        raise CausalityError(f"{where}: {event} has no valid timer cause")
                    once = (role, cause[0], cause[1])
                    if once in used:
                        raise CausalityError(f"{where}: a second event from one cause")
                    used.add(once)

                    at = (cause[0], cause[1])
                    made = judge.effect_at(node, at[0], at[1])
                    if (
                        not (seg.boot_seq <= at[0] < seq)
                        or made is None
                        or judge.effect_role(made[0]) != "timer-set"
                    ):
                        raise CausalityError(
                            f"{where}: {event} is not caused by a timer-set of this segment"
                        )
                    if armed.pop(event[1], None) != at:
                        raise CausalityError(f"{where}: timer {event[1]} was not armed")

                for k, eff in enumerate(record.get("effects", [])):
                    erole = judge.effect_role(eff[0])
                    if erole == "timer-set":
                        armed[eff[1]] = (seq, k)
                    elif erole == "timer-cancel":
                        armed.pop(eff[1], None)

    def project_world(
        self, judge: ConformContext, segments: list[Segment]
    ) -> list[WorldEvent]:
        events: list[WorldEvent] = []
        for seg in segments:
            for record in seg.records:
                event = record["event"]
                if judge.event_role(event[0]) == "timer":
                    events.append(
                        WorldEvent(kind="local", node=seg.node, seq=record["seq"], event=event)
                    )
        return events
