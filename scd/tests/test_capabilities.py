"""Phase 2 tests: Open Capability / Effect-Role Protocol, built-ins, plugin, and teeth.

Run via:
    nix develop -c python3 -m scd.tests.test_capabilities
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
from typing import Any

from scd.roles.builtin import (
    ClockCapability,
    DiskCapability,
    NetCapability,
    OutputCapability,
    TimerCapability,
)
from scd.roles.protocol import (
    Capability,
    CapabilityError,
    CausalityError,
    ConformContext,
    RoleSpec,
    Segment,
    WorldEvent,
)
from scd.roles.registry import CapabilityRegistry, default_registry

ROOT = Path(__file__).resolve().parent.parent.parent
EXAMPLES = ROOT / "tool" / "examples"


def _expect_raises(exc_type: type[Exception], fn: Any, *args: Any, **kwargs: Any) -> Exception:
    try:
        fn(*args, **kwargs)
    except exc_type as exc:
        return exc
    raise AssertionError(f"expected {exc_type.__name__} to be raised, but call succeeded")


# ------------------------------------------------------------------------------
# 1. Manifest validation on real repository examples + registry lifecycle
# ------------------------------------------------------------------------------


def test_default_registry_validates_example_manifests() -> None:
    reg = default_registry()
    assert set(reg.event_roles()) == {
        "disk-ack",
        "disk-read-result",
        "recv",
        "timer",
        "clock",
        "request",
        "restart",
    }
    assert set(reg.effect_roles()) == {
        "disk-write",
        "disk-read",
        "send",
        "timer-set",
        "timer-cancel",
        "clock-read",
        "output",
    }

    for example in ("accepted_job", "heartbeat", "gossip"):
        manifest_path = EXAMPLES / example / "node.json"
        reg.validate_manifest(manifest_path)

    print("default_registry_validates_example_manifests: ok (accepted_job, heartbeat, gossip)")


def test_registry_lifecycle_and_conflicts() -> None:
    reg = default_registry()
    assert isinstance(reg.get("disk"), DiskCapability)
    assert isinstance(reg.get("net"), NetCapability)
    assert isinstance(reg.get("timer"), TimerCapability)
    assert isinstance(reg.get("clock"), ClockCapability)
    assert isinstance(reg.get("output"), OutputCapability)

    # Duplicate capability name rejected
    _expect_raises(CapabilityError, reg.register, DiskCapability())

    # Unregister frees name and roles; re-register succeeds
    removed = reg.unregister("clock")
    assert isinstance(removed, ClockCapability)
    assert "clock" not in reg.event_roles()
    assert "clock-read" not in reg.effect_roles()
    _expect_raises(CapabilityError, reg.get, "clock")
    reg.register(ClockCapability())
    assert "clock" in reg.event_roles()

    # Non-Capability object rejected
    _expect_raises(CapabilityError, reg.register, object())

    # Conflicting role name rejected even under a new capability name
    class ShadowTimer:
        name = "shadow-timer"
        event_roles = {
            "timer": RoleSpec("timer", "event", ("num",), "conflicts with built-in timer")
        }
        effect_roles: dict[str, RoleSpec] = {}

        def init_sim(self, world: Any, config: dict[str, Any]) -> Any:
            return None

        def sim_effect(self, world: Any, node: int, effect: tuple[Any, ...], draw: Any) -> None:
            pass

        def sim_enabled(self, world: Any) -> list[tuple[Any, ...]]:
            return []

        def sim_apply(
            self, world: Any, action: tuple[Any, ...], draw: Any
        ) -> dict[str, Any] | None:
            return None

        def check_causality(self, judge: ConformContext, segments: list[Segment]) -> None:
            pass

        def project_world(
            self, judge: ConformContext, segments: list[Segment]
        ) -> list[WorldEvent]:
            return []

    _expect_raises(CapabilityError, reg.register, ShadowTimer())
    print("registry_lifecycle_and_conflicts: ok")


# ------------------------------------------------------------------------------
# 2. Custom plugin capability: `remote-outbox` with retention-window fault model
# ------------------------------------------------------------------------------


class RemoteOutboxCapability:
    """Custom plugin capability modelling an external outbox provider with retention window.

    - Effect role `publish`: (idempotency_key: num, payload: num)
    - Event role `published`: (idempotency_key: num, status: num)  (1=ok, 2=duplicate)
    - Fault model: provider remembers seen idempotency keys for `retention_ticks`;
      publishing an already-seen key within the retention window yields status=2
      (deduplicated), while after retention expiry the provider forgets it (status=1).
    """

    name: str = "remote-outbox"
    event_roles: dict[str, RoleSpec] = {
        "published": RoleSpec(
            name="published",
            direction="event",
            leading_fields=("num", "num"),
            description="External publish ack: (idempotency_key, status)",
            unique_event=True,
        ),
    }
    effect_roles: dict[str, RoleSpec] = {
        "publish": RoleSpec(
            name="publish",
            direction="effect",
            leading_fields=("num", "num"),
            description="Publish message to external outbox: (idempotency_key, payload)",
        ),
    }

    def init_sim(self, world: Any, config: dict[str, Any]) -> dict[str, Any]:
        retention = int(config.get("retention_ticks", 10))
        state = {
            "retention_ticks": retention,
            "inflight": [],  # list of (due_at, node, key, payload)
            "seen": {},  # key -> last_seen_tick
            "delivered": [],  # list of (tick, node, key, status)
        }
        world.cap_state[self.name] = state
        return state

    def sim_effect(self, world: Any, node: int, effect: tuple[Any, ...], draw: Any) -> None:
        _, key, payload = effect
        st = world.cap_state[self.name]
        delay = draw.delay("outbox")
        st["inflight"].append((world.clock + delay, node, key, payload))

    def sim_enabled(self, world: Any) -> list[tuple[Any, ...]]:
        st = world.cap_state[self.name]
        return [
            ("outbox-deliver", node, key, payload)
            for _, node, key, payload in st["inflight"]
        ]

    def sim_apply(
        self, world: Any, action: tuple[Any, ...], draw: Any
    ) -> dict[str, Any] | None:
        if action[0] != "outbox-deliver":
            return None
        _, node, key, payload = action
        st = world.cap_state[self.name]
        for idx, item in enumerate(st["inflight"]):
            if item[1:] == (node, key, payload):
                due_at = item[0]
                st["inflight"].pop(idx)
                break
        else:
            raise AssertionError(f"no inflight outbox item matching {action}")

        world.clock = max(world.clock, due_at)
        # Expire keys outside the retention window
        cutoff = world.clock - st["retention_ticks"]
        st["seen"] = {k: t for k, t in st["seen"].items() if t > cutoff}
        if key in st["seen"]:
            status = 2  # deduplicated within retention window
        else:
            status = 1  # newly accepted (first time or post-expiry)
            st["seen"][key] = world.clock

        st["delivered"].append((world.clock, node, key, status))
        ev_tag = world.event_tag_for_role("published")
        event = (ev_tag, key, status)
        return {"kind": "outbox-deliver", "node": node, "event": event, "status": status}

    def check_causality(self, judge: ConformContext, segments: list[Segment]) -> None:
        for seg in segments:
            node = seg.node
            used: set[tuple[Any, ...]] = set()
            for record in seg.records:
                seq = record["seq"]
                event = record["event"]
                if judge.event_role(event[0]) != "published":
                    continue
                cause = record.get("cause")
                if not (
                    isinstance(cause, (list, tuple))
                    and len(cause) == 2
                    and all(type(x) is int for x in cause)
                ):
                    raise CausalityError(
                        f"causality: node {node} record {seq}: published missing cause"
                    )
                once = ("published", cause[0], cause[1])
                if once in used:
                    raise CausalityError(
                        f"causality: node {node} record {seq}: duplicate published for {cause}"
                    )
                used.add(once)
                at = (cause[0], cause[1])
                made = judge.effect_at(node, at[0], at[1])
                if (
                    not (seg.boot_seq <= at[0] < seq)
                    or made is None
                    or judge.effect_role(made[0]) != "publish"
                    or made[1] != event[1]
                ):
                    raise CausalityError(
                        f"causality: node {node} record {seq}: published {event} does not "
                        f"match a prior publish in this segment"
                    )

    def project_world(
        self, judge: ConformContext, segments: list[Segment]
    ) -> list[WorldEvent]:
        out: list[WorldEvent] = []
        for seg in segments:
            for record in seg.records:
                event = record["event"]
                if judge.event_role(event[0]) == "published":
                    out.append(
                        WorldEvent(kind="local", node=seg.node, seq=record["seq"], event=event)
                    )
        return out


class _MiniDraw:
    def __init__(self, delays: list[int]) -> None:
        self._delays = list(delays)

    def delay(self, kind: str) -> int:
        return self._delays.pop(0) if self._delays else 1


class _RegistrySimWorld:
    """Minimal registry-driven simulation harness exercising Capability hooks directly."""

    def __init__(self, registry: CapabilityRegistry, manifest: dict[str, Any], config: dict[str, Any]) -> None:
        self.registry = registry
        self.manifest = manifest
        self.n = 1
        self.clock = 0
        self.cap_state: dict[str, Any] = {}
        for cap in registry.capabilities():
            cap.init_sim(self, config.get(cap.name, {}))

    def event_tag_for_role(self, role: str) -> str:
        for tag, spec in self.manifest["events"].items():
            if spec["role"] == role:
                return tag
        raise KeyError(role)

    def dispatch_effect(self, node: int, effect: tuple[Any, ...], draw: Any) -> None:
        role = self.manifest["effects"][effect[0]]["role"]
        cap = self.registry.capability_for_effect_role(role)
        cap.sim_effect(self, node, effect, draw)

    def enabled(self) -> list[tuple[Any, ...]]:
        acts: list[tuple[Any, ...]] = []
        for cap in self.registry.capabilities():
            acts.extend(cap.sim_enabled(self))
        return acts

    def apply(self, action: tuple[Any, ...], draw: Any) -> dict[str, Any]:
        for cap in self.registry.capabilities():
            rec = cap.sim_apply(self, action, draw)
            if rec is not None:
                return rec
        raise AssertionError(f"no capability handled action {action!r}")


def test_custom_remote_outbox_plugin() -> None:
    outbox_manifest = {
        "name": "outbox_demo",
        "spec": "spec.shen",
        "step": "outbox.step",
        "init": "outbox.init",
        "state": ["num"],
        "events": {
            "restart": {"role": "restart"},
            "submit": {"role": "request", "fields": ["num", "num"]},
            "pub_ack": {"role": "published", "fields": ["num", "num"]},
        },
        "effects": {
            "pub": {"role": "publish", "fields": ["num", "num"]},
            "reply": {"role": "output", "fields": ["num", "num"]},
        },
        "max_effects": 2,
    }

    # Default registry MUST reject outbox_manifest (unregistered roles)
    base_reg = default_registry()
    _expect_raises(CapabilityError, base_reg.validate_manifest, outbox_manifest)

    # Register plugin -> validates cleanly
    reg = default_registry()
    outbox_cap = RemoteOutboxCapability()
    assert isinstance(outbox_cap, Capability)
    reg.register(outbox_cap)
    reg.validate_manifest(outbox_manifest)

    # Registry-driven simulation step exercising normal delivery, dedup, and retention expiry
    world = _RegistrySimWorld(reg, outbox_manifest, {"remote-outbox": {"retention_ticks": 10}})
    draw = _MiniDraw([2, 3, 20])
    world.dispatch_effect(0, ("pub", 42, 999), draw)
    world.dispatch_effect(0, ("pub", 42, 999), draw)
    world.dispatch_effect(0, ("pub", 42, 999), draw)

    acts = world.enabled()
    assert len(acts) == 3 and all(a[0] == "outbox-deliver" for a in acts)
    r1 = world.apply(acts[0], draw)
    assert r1["event"] == ("pub_ack", 42, 1)  # first publish accepted at t=2
    r2 = world.apply(acts[1], draw)
    assert r2["event"] == ("pub_ack", 42, 2)  # deduplicated at t=5 (within 10-tick window)
    r3 = world.apply(acts[2], draw)
    assert r3["event"] == ("pub_ack", 42, 1)  # retention expired at t=25 -> accepted again

    # Causality check on valid WAL log passes
    valid_logs = [
        {
            "records": [
                {"seq": 0, "boot": {"node": 0, "nodes": 1, "init": [0]}},
                {"seq": 1, "event": ["restart"], "effects": [], "post": [0]},
                {"seq": 2, "event": ["submit", 42, 999], "effects": [["pub", 42, 999]], "post": [1]},
                {
                    "seq": 3,
                    "event": ["pub_ack", 42, 1],
                    "cause": [2, 0],
                    "effects": [["reply", 42, 1]],
                    "post": [2],
                },
            ],
            "rows": [],
        }
    ]
    judge, segs = ConformContext.from_logs(
        outbox_manifest, valid_logs, received={0: [["reply", 42, 1]]}
    )
    reg.check_all_causality(judge, segs)

    # Causality check on forged `published` event fails
    bad_logs = copy.deepcopy(valid_logs)
    bad_logs[0]["records"][3]["event"] = ["pub_ack", 99, 1]  # key mismatch with publish(42)
    bad_judge, bad_segs = ConformContext.from_logs(outbox_manifest, bad_logs)
    _expect_raises(CausalityError, reg.check_all_causality, bad_judge, bad_segs)

    print("custom_remote_outbox_plugin: ok")


# ------------------------------------------------------------------------------
# 3. Manifest validation teeth (must fail with CapabilityError)
# ------------------------------------------------------------------------------


def test_manifest_validation_teeth() -> None:
    reg = default_registry()
    base = json.loads((EXAMPLES / "heartbeat" / "node.json").read_text())

    # Tooth 1: unregistered effect role
    m1 = copy.deepcopy(base)
    m1["effects"]["magic"] = {"role": "teleport", "fields": ["num"]}
    _expect_raises(CapabilityError, reg.validate_manifest, m1)

    # Tooth 2: unregistered event role
    m2 = copy.deepcopy(base)
    m2["events"]["alien"] = {"role": "teleported", "fields": ["num"]}
    _expect_raises(CapabilityError, reg.validate_manifest, m2)

    # Tooth 3: wrong leading field shape on registered role
    m3 = copy.deepcopy(base)
    m3["effects"]["arm"] = {"role": "timer-set", "fields": ["sym", "num"]}
    _expect_raises(CapabilityError, reg.validate_manifest, m3)

    # Tooth 4: too few leading fields on registered role
    m4 = copy.deepcopy(base)
    m4["effects"]["arm"] = {"role": "timer-set", "fields": ["num"]}
    _expect_raises(CapabilityError, reg.validate_manifest, m4)

    # Tooth 5: duplicate unique_event role
    m5 = copy.deepcopy(base)
    m5["events"]["tick2"] = {"role": "timer", "fields": ["num"]}
    _expect_raises(CapabilityError, reg.validate_manifest, m5)

    # Tooth 6: send effect with broken deliver target
    m6 = copy.deepcopy(base)
    m6["effects"]["ping"]["deliver"] = "status"  # not a recv event
    _expect_raises(CapabilityError, reg.validate_manifest, m6)

    print("manifest_validation_teeth: ok (6/6 negative controls rejected)")


# ------------------------------------------------------------------------------
# 4. Built-in causality violation teeth + mutant no-op capability tooth
# ------------------------------------------------------------------------------


def _disk_manifest() -> dict[str, Any]:
    return json.loads((EXAMPLES / "accepted_job" / "node.json").read_text())


def _heartbeat_manifest() -> dict[str, Any]:
    return json.loads((EXAMPLES / "heartbeat" / "node.json").read_text())


def _make_disk_cases() -> list[tuple[str, ConformContext, list[Segment]]]:
    manifest = _disk_manifest()
    cases: list[tuple[str, ConformContext, list[Segment]]] = []

    # Violation 1: disk-ack BEFORE disk-write (cause points to future seq 3 from seq 2)
    logs_ack_before_write = [
        {
            "records": [
                {"seq": 0, "boot": {"node": 0, "nodes": 1, "init": []}},
                {"seq": 1, "event": ["restart"], "effects": [], "post": []},
                {"seq": 2, "event": ["written", 7], "cause": [3, 0], "effects": [], "post": []},
                {"seq": 3, "event": ["submit", 1, 10, 20], "effects": [["write", 7, 1, 10, 20]], "post": []},
            ],
            "rows": [[3, 0, 1, 10, 20]],
        }
    ]
    cases.append(("disk-ack-before-write", *ConformContext.from_logs(manifest, logs_ack_before_write)))

    # Violation 2: disk-ack for write not present in durable rows
    logs_undurable_ack = [
        {
            "records": [
                {"seq": 0, "boot": {"node": 0, "nodes": 1, "init": []}},
                {"seq": 1, "event": ["restart"], "effects": [], "post": []},
                {"seq": 2, "event": ["submit", 1, 10, 20], "effects": [["write", 7, 1, 10, 20]], "post": []},
                {"seq": 3, "event": ["written", 7], "cause": [2, 0], "effects": [], "post": []},
            ],
            "rows": [],
        }
    ]
    cases.append(("disk-ack-not-durable", *ConformContext.from_logs(manifest, logs_undurable_ack)))

    # Violation 3: out-of-order disk-acks (ack for second write arrives before first)
    logs_ooo_ack = [
        {
            "records": [
                {"seq": 0, "boot": {"node": 0, "nodes": 1, "init": []}},
                {"seq": 1, "event": ["restart"], "effects": [], "post": []},
                {
                    "seq": 2,
                    "event": ["submit", 1, 10, 20],
                    "effects": [["write", 1, 1, 10, 20], ["write", 2, 2, 30, 40]],
                    "post": [],
                },
                {"seq": 3, "event": ["written", 2], "cause": [2, 1], "effects": [], "post": []},
                {"seq": 4, "event": ["written", 1], "cause": [2, 0], "effects": [], "post": []},
            ],
            "rows": [[2, 0, 1, 10, 20], [2, 1, 2, 30, 40]],
        }
    ]
    cases.append(("disk-ack-out-of-order", *ConformContext.from_logs(manifest, logs_ooo_ack)))

    # Violation 4: disk-read-result misses a prior durable write
    logs_stale_read = [
        {
            "records": [
                {"seq": 0, "boot": {"node": 0, "nodes": 1, "init": []}},
                {"seq": 1, "event": ["restart"], "effects": [], "post": []},
                {"seq": 2, "event": ["submit", 1, 10, 20], "effects": [["write", 1, 1, 10, 20]], "post": []},
                {"seq": 3, "event": ["written", 1], "cause": [2, 0], "effects": [["read", 2, 1]], "post": []},
                {"seq": 4, "event": ["loaded", 2, 1, 0, 0, 0], "cause": [3, 0], "effects": [], "post": []},
            ],
            "rows": [[2, 0, 1, 10, 20]],
        }
    ]
    cases.append(("disk-read-stale", *ConformContext.from_logs(manifest, logs_stale_read)))

    # Violation 5: non-prefix durability on crash (write 2 durable, write 1 lost)
    logs_non_prefix = [
        {
            "records": [
                {"seq": 0, "boot": {"node": 0, "nodes": 1, "init": []}},
                {"seq": 1, "event": ["restart"], "effects": [], "post": []},
                {
                    "seq": 2,
                    "event": ["submit", 1, 10, 20],
                    "effects": [["write", 1, 1, 10, 20], ["write", 2, 2, 30, 40]],
                    "post": [],
                },
            ],
            "rows": [[2, 1, 2, 30, 40]],
        }
    ]
    cases.append(("disk-non-prefix-crash", *ConformContext.from_logs(manifest, logs_non_prefix)))

    return cases


def _make_net_cases() -> list[tuple[str, ConformContext, list[Segment]]]:
    manifest = _heartbeat_manifest()
    cases: list[tuple[str, ConformContext, list[Segment]]] = []

    # Violation 1: causal cycle (node 0 recvs from node 1 before sending; node 1 recvs from node 0 before sending)
    logs_cycle = [
        {
            "records": [
                {"seq": 0, "boot": {"node": 0, "nodes": 2, "init": [0, 0, 0, 0]}},
                {"seq": 1, "event": ["pinged", 1, 10], "cause": [1, 2, 0], "effects": [], "post": []},
                {"seq": 2, "event": ["status", 1], "effects": [["ping", 1, 20]], "post": []},
            ],
            "rows": [],
        },
        {
            "records": [
                {"seq": 0, "boot": {"node": 1, "nodes": 2, "init": [0, 0, 0, 0]}},
                {"seq": 1, "event": ["pinged", 0, 20], "cause": [0, 2, 0], "effects": [], "post": []},
                {"seq": 2, "event": ["status", 1], "effects": [["ping", 0, 10]], "post": []},
            ],
            "rows": [],
        },
    ]
    cases.append(("net-causal-cycle", *ConformContext.from_logs(manifest, logs_cycle)))

    # Violation 2: payload mismatch
    logs_mismatch = [
        {
            "records": [
                {"seq": 0, "boot": {"node": 0, "nodes": 2, "init": [0, 0, 0, 0]}},
                {"seq": 1, "event": ["status", 1], "effects": [["ping", 1, 20]], "post": []},
            ],
            "rows": [],
        },
        {
            "records": [
                {"seq": 0, "boot": {"node": 1, "nodes": 2, "init": [0, 0, 0, 0]}},
                {"seq": 1, "event": ["pinged", 0, 999], "cause": [0, 1, 0], "effects": [], "post": []},
            ],
            "rows": [],
        },
    ]
    cases.append(("net-payload-mismatch", *ConformContext.from_logs(manifest, logs_mismatch)))

    # Violation 3: duplicate recv from the same send cause
    logs_dup_recv = [
        {
            "records": [
                {"seq": 0, "boot": {"node": 0, "nodes": 2, "init": [0, 0, 0, 0]}},
                {"seq": 1, "event": ["status", 1], "effects": [["ping", 1, 20]], "post": []},
            ],
            "rows": [],
        },
        {
            "records": [
                {"seq": 0, "boot": {"node": 1, "nodes": 2, "init": [0, 0, 0, 0]}},
                {"seq": 1, "event": ["pinged", 0, 20], "cause": [0, 1, 0], "effects": [], "post": []},
                {"seq": 2, "event": ["pinged", 0, 20], "cause": [0, 1, 0], "effects": [], "post": []},
            ],
            "rows": [],
        },
    ]
    cases.append(("net-dup-cause", *ConformContext.from_logs(manifest, logs_dup_recv)))

    return cases


def _make_timer_cases() -> list[tuple[str, ConformContext, list[Segment]]]:
    manifest = _heartbeat_manifest()
    cases: list[tuple[str, ConformContext, list[Segment]]] = []

    # Violation 1: cross-segment timer firing (armed in segment 0, fires after reboot in segment 2)
    logs_cross_seg = [
        {
            "records": [
                {"seq": 0, "boot": {"node": 0, "nodes": 1, "init": [0, 0, 0, 0]}},
                {"seq": 1, "event": ["restart"], "effects": [["arm", 1, 50]], "post": []},
                {"seq": 2, "boot": {"node": 0, "nodes": 1, "init": [0, 0, 0, 0]}},
                {"seq": 3, "event": ["restart"], "effects": [], "post": []},
                {"seq": 4, "event": ["tick", 1], "cause": [1, 0], "effects": [], "post": []},
            ],
            "rows": [],
        }
    ]
    cases.append(("timer-cross-segment", *ConformContext.from_logs(manifest, logs_cross_seg)))

    # Violation 2: firing a cancelled timer
    logs_cancelled = [
        {
            "records": [
                {"seq": 0, "boot": {"node": 0, "nodes": 1, "init": [0, 0, 0, 0]}},
                {"seq": 1, "event": ["restart"], "effects": [["arm", 1, 50]], "post": []},
                {"seq": 2, "event": ["stop", 0], "effects": [["disarm", 1]], "post": []},
                {"seq": 3, "event": ["tick", 1], "cause": [1, 0], "effects": [], "post": []},
            ],
            "rows": [],
        }
    ]
    cases.append(("timer-cancelled", *ConformContext.from_logs(manifest, logs_cancelled)))

    return cases


def _make_clock_cases() -> list[tuple[str, ConformContext, list[Segment]]]:
    manifest = _heartbeat_manifest()
    # Violation: backward clock within a single segment (100 -> 50)
    logs_backward = [
        {
            "records": [
                {"seq": 0, "boot": {"node": 0, "nodes": 1, "init": [0, 0, 0, 0]}},
                {"seq": 1, "event": ["restart"], "effects": [["now", 1]], "post": []},
                {"seq": 2, "event": ["clocked", 1, 100], "cause": [1, 0], "effects": [["now", 2]], "post": []},
                {"seq": 3, "event": ["clocked", 2, 50], "cause": [2, 0], "effects": [], "post": []},
            ],
            "rows": [],
        }
    ]
    return [("clock-backward-in-segment", *ConformContext.from_logs(manifest, logs_backward))]


def _make_output_cases() -> list[tuple[str, ConformContext, list[Segment]]]:
    manifest = _heartbeat_manifest()
    cases: list[tuple[str, ConformContext, list[Segment]]] = []

    # Violation 1: forged client output not in log
    logs_forged = [
        {
            "records": [
                {"seq": 0, "boot": {"node": 0, "nodes": 1, "init": [0, 0, 0, 0]}},
                {"seq": 1, "event": ["status", 1], "effects": [["report", 1, 0, 0, 0]], "post": []},
            ],
            "rows": [],
        }
    ]
    cases.append(
        (
            "output-forged",
            *ConformContext.from_logs(
                manifest, logs_forged, received={0: [["report", 99, 1, 2, 3]]}
            ),
        )
    )

    # Violation 2: client received output more times than log emitted it
    cases.append(
        (
            "output-over-delivered",
            *ConformContext.from_logs(
                manifest,
                logs_forged,
                received={0: [["report", 1, 0, 0, 0], ["report", 1, 0, 0, 0]]},
            ),
        )
    )

    # Violation 3: request carrying a non-None cause
    logs_caused_req = [
        {
            "records": [
                {"seq": 0, "boot": {"node": 0, "nodes": 1, "init": [0, 0, 0, 0]}},
                {"seq": 1, "event": ["status", 1], "cause": [0, 0], "effects": [], "post": []},
            ],
            "rows": [],
        }
    ]
    cases.append(("request-with-cause", *ConformContext.from_logs(manifest, logs_caused_req)))

    return cases


def assert_causality_teeth(
    cap: Capability, violations: list[tuple[str, ConformContext, list[Segment]]]
) -> None:
    """Causality-tooth harness: every seeded violation MUST raise CausalityError."""
    for label, judge, segs in violations:
        try:
            cap.check_causality(judge, segs)
        except CausalityError:
            continue
        raise AssertionError(
            f"causality tooth failed: capability {cap.name!r} accepted violation {label!r}"
        )


def test_builtin_causality_positive_and_teeth() -> None:
    reg = default_registry()

    # Positive control: clock resets across boot boundary (100 in seg 0 -> 5 in seg 2) MUST pass
    hb_manifest = _heartbeat_manifest()
    valid_clock_reset = [
        {
            "records": [
                {"seq": 0, "boot": {"node": 0, "nodes": 1, "init": [0, 0, 0, 0]}},
                {"seq": 1, "event": ["restart"], "effects": [["now", 1]], "post": []},
                {"seq": 2, "event": ["clocked", 1, 100], "cause": [1, 0], "effects": [], "post": []},
                {"seq": 3, "boot": {"node": 0, "nodes": 1, "init": [0, 0, 0, 0]}},
                {"seq": 4, "event": ["restart"], "effects": [["now", 2]], "post": []},
                {"seq": 5, "event": ["clocked", 2, 5], "cause": [4, 0], "effects": [], "post": []},
            ],
            "rows": [],
        }
    ]
    ok_judge, ok_segs = ConformContext.from_logs(hb_manifest, valid_clock_reset)
    reg.check_all_causality(ok_judge, ok_segs)

    # Positive control: valid disk write -> ack -> read sees durable value
    disk_manifest = _disk_manifest()
    valid_disk_logs = [
        {
            "records": [
                {"seq": 0, "boot": {"node": 0, "nodes": 1, "init": []}},
                {"seq": 1, "event": ["restart"], "effects": [], "post": []},
                {"seq": 2, "event": ["submit", 1, 10, 20], "effects": [["write", 1, 1, 10, 20]], "post": []},
                {"seq": 3, "event": ["written", 1], "cause": [2, 0], "effects": [["read", 2, 1]], "post": []},
                {"seq": 4, "event": ["loaded", 2, 1, 1, 10, 20], "cause": [3, 0], "effects": [["reply", 1, "ok", 10]], "post": []},
            ],
            "rows": [[2, 0, 1, 10, 20]],
        }
    ]
    d_judge, d_segs = ConformContext.from_logs(
        disk_manifest, valid_disk_logs, received={0: [["reply", 1, "ok", 10]]}
    )
    reg.check_all_causality(d_judge, d_segs)
    world_events = reg.project_all_world(d_judge, d_segs)
    assert any(ev.kind == "sync" for ev in world_events)

    # Negative controls: each built-in capability MUST reject all of its violations
    cap_cases: list[tuple[Capability, list[tuple[str, ConformContext, list[Segment]]]]] = [
        (DiskCapability(), _make_disk_cases()),
        (NetCapability(), _make_net_cases()),
        (TimerCapability(), _make_timer_cases()),
        (ClockCapability(), _make_clock_cases()),
        (OutputCapability(), _make_output_cases()),
    ]
    total_violations = 0
    for cap, cases in cap_cases:
        assert_causality_teeth(cap, cases)
        # Also verify check_all_causality on default_registry() rejects every violation
        for label, judge, segs in cases:
            _expect_raises(CausalityError, reg.check_all_causality, judge, segs)
            total_violations += 1

    print(f"builtin_causality_positive_and_teeth: ok ({total_violations} violations rejected)")


def test_mutant_noop_capability_caught_by_teeth() -> None:
    """Tooth on the teeth: a mutant capability with a no-op check_causality MUST be caught."""

    class MutantDiskCapability(DiskCapability):
        def check_causality(self, judge: ConformContext, segments: list[Segment]) -> None:
            return  # deliberate mutant: disables all disk causality checks

    class MutantClockCapability(ClockCapability):
        def check_causality(self, judge: ConformContext, segments: list[Segment]) -> None:
            return  # deliberate mutant: disables monotonic clock check

    class MutantOutputCapability(OutputCapability):
        def check_causality(self, judge: ConformContext, segments: list[Segment]) -> None:
            return  # deliberate mutant: disables forged output check

    _expect_raises(AssertionError, assert_causality_teeth, MutantDiskCapability(), _make_disk_cases())
    _expect_raises(AssertionError, assert_causality_teeth, MutantClockCapability(), _make_clock_cases())
    _expect_raises(AssertionError, assert_causality_teeth, MutantOutputCapability(), _make_output_cases())

    print("mutant_noop_capability_caught_by_teeth: ok (3/3 no-op mutants caught)")


def main() -> int:
    test_default_registry_validates_example_manifests()
    test_registry_lifecycle_and_conflicts()
    test_custom_remote_outbox_plugin()
    test_manifest_validation_teeth()
    test_builtin_causality_positive_and_teeth()
    test_mutant_noop_capability_caught_by_teeth()
    print("ALL CAPABILITY PROTOCOL TESTS & TEETH PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
