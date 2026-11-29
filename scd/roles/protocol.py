"""Open Capability / Effect-Role Protocol (`scd/roles/protocol.py`).

Defines the uniform registration contract implemented by both built-in
capabilities (`disk`, `net`, `timer`, `clock`, `output`) and application
capabilities (`remote_outbox`, `exchange_session`, `sql_tx`, etc.).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


class CapabilityError(ValueError):
    """Raised when a capability registration or manifest role check fails."""


class CausalityError(ValueError):
    """Raised when a WAL log violates a capability's causality rules."""


def freeze_value(value: Any) -> Any:
    """Convert nested JSON lists into hashable nested tuples."""
    if isinstance(value, list):
        return tuple(freeze_value(v) for v in value)
    if isinstance(value, tuple):
        return tuple(freeze_value(v) for v in value)
    return value


@dataclass(frozen=True)
class RoleSpec:
    """Declaration of one event or effect role owned by a Capability."""

    name: str
    direction: str  # "event" or "effect"
    leading_fields: tuple[Any, ...] = ()
    description: str = ""
    unique_event: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise CapabilityError(f"role name must be a non-empty string: {self.name!r}")
        if self.direction not in ("event", "effect"):
            raise CapabilityError(
                f"role {self.name!r}: direction must be 'event' or 'effect', got {self.direction!r}"
            )
        if self.unique_event and self.direction != "event":
            raise CapabilityError(
                f"role {self.name!r}: unique_event=True is only valid for event roles"
            )
        object.__setattr__(self, "leading_fields", tuple(self.leading_fields))

    def check_fields(self, tag: str, expanded_fields: list[Any]) -> None:
        """Verify that `expanded_fields` satisfies this role's leading field shapes."""
        if len(expanded_fields) < len(self.leading_fields):
            raise CapabilityError(
                f"{tag} (role {self.name!r}): requires at least {len(self.leading_fields)} "
                f"leading fields {list(self.leading_fields)}, got {expanded_fields}"
            )
        for idx, expected in enumerate(self.leading_fields):
            if expected is None or expected == "*":
                continue
            actual = expanded_fields[idx]
            if actual != expected:
                raise CapabilityError(
                    f"{tag} (role {self.name!r}): field[{idx}] must be {expected!r}, got {actual!r}"
                )


@dataclass(frozen=True)
class Segment:
    """One boot-to-crash (or boot-to-EOF) segment of a node's WAL events.log."""

    node: int
    boot_seq: int
    records: tuple[dict[str, Any], ...]
    boot: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class WorldEvent:
    """A world-level trace event projected from WAL segments."""

    kind: str
    node: int
    seq: int | None = None
    event: Any = None
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"kind": self.kind, "node": self.node}
        if self.seq is not None:
            out["seq"] = self.seq
        if self.event is not None:
            out["event"] = self.event
        out.update(self.data)
        return out


class ConformContext:
    """Shared WAL conformance context passed to capability causality/projection hooks.

    Works with either a `scd.core.schema.Schema` instance or a raw manifest dict
    (so custom plugin capabilities can be judged even before Schema v2 hardcodes
    their role names).
    """

    def __init__(
        self,
        manifest_or_schema: Any,
        logs: list[dict[str, Any]],
        received: dict[int, list[Any]] | None = None,
    ) -> None:
        self.logs = logs
        self.nodes = len(logs)
        self.received: dict[int, list[Any]] = dict(received or {})

        if hasattr(manifest_or_schema, "manifest"):
            self.schema = manifest_or_schema
            self.manifest = manifest_or_schema.manifest
        elif isinstance(manifest_or_schema, dict):
            self.schema = None
            self.manifest = manifest_or_schema
        else:
            raise TypeError(f"expected Schema or manifest dict, got {type(manifest_or_schema)!r}")

        self._event_specs: dict[str, dict[str, Any]] = dict(self.manifest.get("events", {}))
        self._effect_specs: dict[str, dict[str, Any]] = dict(self.manifest.get("effects", {}))
        self._event_roles_present: set[str] = {
            spec["role"] for spec in self._event_specs.values() if "role" in spec
        }

        # Index all emitted effects by node -> {(seq, k): effect}
        self.effects: list[dict[tuple[int, int], list[Any]]] = [
            {
                (r["seq"], k): e
                for r in log.get("records", [])
                for k, e in enumerate(r.get("effects", []))
            }
            for log in logs
        ]

    @classmethod
    def from_logs(
        cls,
        manifest_or_schema: Any,
        logs: list[dict[str, Any]],
        received: dict[int, list[Any]] | None = None,
    ) -> tuple[ConformContext, list[Segment]]:
        """Build a ConformContext and split all node logs into boot-delimited Segments."""
        ctx = cls(manifest_or_schema, logs, received=received)
        segments: list[Segment] = []
        for node, log in enumerate(logs):
            current_boot: dict[str, Any] | None = None
            current_boot_seq: int | None = None
            current_records: list[dict[str, Any]] = []
            for record in log.get("records", []):
                if "boot" in record:
                    if current_boot_seq is not None:
                        segments.append(
                            Segment(
                                node=node,
                                boot_seq=current_boot_seq,
                                records=tuple(current_records),
                                boot=current_boot or {},
                            )
                        )
                    current_boot = record["boot"]
                    current_boot_seq = record["seq"]
                    current_records = []
                else:
                    if current_boot_seq is None:
                        raise CausalityError(
                            f"causality: node {node} record {record.get('seq')} appears before boot"
                        )
                    current_records.append(record)
            if current_boot_seq is not None:
                segments.append(
                    Segment(
                        node=node,
                        boot_seq=current_boot_seq,
                        records=tuple(current_records),
                        boot=current_boot or {},
                    )
                )
        return ctx, segments

    def event_role(self, tag: str) -> str | None:
        spec = self._event_specs.get(tag)
        return spec.get("role") if spec else None

    def effect_role(self, tag: str) -> str | None:
        spec = self._effect_specs.get(tag)
        return spec.get("role") if spec else None

    def effect_deliver(self, tag: str) -> str | None:
        spec = self._effect_specs.get(tag)
        return spec.get("deliver") if spec else None

    def has_event_role(self, role: str) -> bool:
        return role in self._event_roles_present

    def effect_at(self, node: int, seq: int, k: int) -> list[Any] | None:
        if not (0 <= node < self.nodes):
            return None
        return self.effects[node].get((seq, k))

    def durable_rows(self, node: int) -> list[list[Any]]:
        if not (0 <= node < self.nodes):
            return []
        return list(self.logs[node].get("rows", []))

    def default_event_fields(self, tag: str, start_idx: int = 0) -> list[Any]:
        """Return default values for event `tag`'s fields starting at `start_idx`."""
        if self.schema is not None:
            fields = self.schema.events[tag].fields[start_idx:]
            return list(self.schema.default(fields))
        from scd.core.schema import expand

        raw_fields = self._event_specs[tag].get("fields", [])[start_idx:]
        symbols = list(self.manifest.get("symbols", []))
        default_sym = symbols[0] if symbols else None

        def _default(shape: Any) -> Any:
            if isinstance(shape, list):
                return [_default(p) for p in shape]
            if shape == "num":
                return 0
            if shape == "bool":
                return False
            return default_sym

        return [_default(expand(f)) for f in raw_fields]


@runtime_checkable
class Capability(Protocol):
    """Open protocol for effect/event capabilities across schema, sim, host, and judge."""

    name: str
    event_roles: dict[str, RoleSpec]
    effect_roles: dict[str, RoleSpec]

    def init_sim(self, world: Any, config: dict[str, Any]) -> Any: ...

    def sim_effect(self, world: Any, node: int, effect: tuple[Any, ...], draw: Any) -> None: ...

    def sim_enabled(self, world: Any) -> list[tuple[Any, ...]]: ...

    def sim_apply(self, world: Any, action: tuple[Any, ...], draw: Any) -> dict[str, Any] | None: ...

    def check_causality(self, judge: ConformContext, segments: list[Segment]) -> None: ...

    def project_world(self, judge: ConformContext, segments: list[Segment]) -> list[WorldEvent]: ...
