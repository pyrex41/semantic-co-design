"""Capability registry and manifest/causality dispatch (`scd/roles/registry.py`)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from scd.core.schema import SchemaError, expand
from scd.roles.builtin import BUILTIN_CAPABILITIES
from scd.roles.protocol import (
    Capability,
    CapabilityError,
    ConformContext,
    RoleSpec,
    Segment,
    WorldEvent,
)


class CapabilityRegistry:
    """Central registry mapping capability names and event/effect roles to implementations."""

    def __init__(self) -> None:
        self._caps: dict[str, Capability] = {}
        self._event_roles: dict[str, tuple[RoleSpec, Capability]] = {}
        self._effect_roles: dict[str, tuple[RoleSpec, Capability]] = {}

    def register(self, cap: Capability) -> None:
        """Register a Capability, rejecting duplicate names or conflicting roles."""
        if not isinstance(cap, Capability):
            raise CapabilityError(
                f"object {cap!r} does not satisfy the Capability protocol"
            )
        name = cap.name
        if not isinstance(name, str) or not name:
            raise CapabilityError(f"capability name must be a non-empty string: {name!r}")
        if name in self._caps:
            raise CapabilityError(f"capability {name!r} is already registered")

        # Validate role specs before mutating registry state
        ev_roles = dict(cap.event_roles)
        ef_roles = dict(cap.effect_roles)
        for role_name, spec in ev_roles.items():
            if not isinstance(spec, RoleSpec) or spec.direction != "event" or spec.name != role_name:
                raise CapabilityError(
                    f"capability {name!r}: invalid event RoleSpec for {role_name!r}: {spec!r}"
                )
            if role_name in self._event_roles:
                owner = self._event_roles[role_name][1].name
                raise CapabilityError(
                    f"event role {role_name!r} already registered by capability {owner!r}"
                )
        for role_name, spec in ef_roles.items():
            if not isinstance(spec, RoleSpec) or spec.direction != "effect" or spec.name != role_name:
                raise CapabilityError(
                    f"capability {name!r}: invalid effect RoleSpec for {role_name!r}: {spec!r}"
                )
            if role_name in self._effect_roles:
                owner = self._effect_roles[role_name][1].name
                raise CapabilityError(
                    f"effect role {role_name!r} already registered by capability {owner!r}"
                )

        self._caps[name] = cap
        for role_name, spec in ev_roles.items():
            self._event_roles[role_name] = (spec, cap)
        for role_name, spec in ef_roles.items():
            self._effect_roles[role_name] = (spec, cap)

    def unregister(self, name: str) -> Capability:
        """Remove a registered capability and free its event/effect roles."""
        if name not in self._caps:
            raise CapabilityError(f"capability {name!r} is not registered")
        cap = self._caps.pop(name)
        for role_name in list(cap.event_roles):
            self._event_roles.pop(role_name, None)
        for role_name in list(cap.effect_roles):
            self._effect_roles.pop(role_name, None)
        return cap

    def get(self, name: str) -> Capability:
        """Return a registered capability by name, or raise CapabilityError."""
        if name not in self._caps:
            raise CapabilityError(f"capability {name!r} is not registered")
        return self._caps[name]

    def capabilities(self) -> tuple[Capability, ...]:
        """Return all registered capabilities in registration order."""
        return tuple(self._caps.values())

    def event_roles(self) -> dict[str, RoleSpec]:
        """Return a mapping of all registered event role names to their RoleSpec."""
        return {name: spec for name, (spec, _) in self._event_roles.items()}

    def effect_roles(self) -> dict[str, RoleSpec]:
        """Return a mapping of all registered effect role names to their RoleSpec."""
        return {name: spec for name, (spec, _) in self._effect_roles.items()}

    def capability_for_event_role(self, role: str) -> Capability:
        if role not in self._event_roles:
            raise CapabilityError(f"unregistered event role {role!r}")
        return self._event_roles[role][1]

    def capability_for_effect_role(self, role: str) -> Capability:
        if role not in self._effect_roles:
            raise CapabilityError(f"unregistered effect role {role!r}")
        return self._effect_roles[role][1]

    def validate_manifest(self, manifest: dict[str, Any] | str | Path) -> None:
        """Validate all event/effect roles and leading field shapes in a manifest.

        Accepts either a parsed manifest dict or a path to a `node.json` file.
        Raises `CapabilityError` on unregistered roles, malformed leading fields,
        duplicate `unique_event` roles, or capability-specific manifest violations.
        """
        if not isinstance(manifest, dict):
            manifest = json.loads(Path(manifest).read_text())

        events = manifest.get("events")
        effects = manifest.get("effects")
        if not isinstance(events, dict):
            raise CapabilityError("manifest 'events' must be a dict")
        if not isinstance(effects, dict):
            raise CapabilityError("manifest 'effects' must be a dict")

        seen_unique: dict[str, str] = {}
        for tag, spec in events.items():
            if not isinstance(spec, dict):
                raise CapabilityError(f"event {tag!r}: specification must be a dict")
            role = spec.get("role")
            if role not in self._event_roles:
                raise CapabilityError(
                    f"event {tag!r}: unregistered event role {role!r} "
                    f"(registered: {sorted(self._event_roles)})"
                )
            role_spec = self._event_roles[role][0]
            try:
                expanded = [expand(f) for f in spec.get("fields", [])]
            except SchemaError as exc:
                raise CapabilityError(f"event {tag!r}: invalid field shape: {exc}") from None
            role_spec.check_fields(f"event {tag!r}", expanded)
            if role_spec.unique_event:
                if role in seen_unique:
                    raise CapabilityError(
                        f"event {tag!r}: duplicate unique event role {role!r} "
                        f"(already declared by {seen_unique[role]!r})"
                    )
                seen_unique[role] = tag

        for tag, spec in effects.items():
            if not isinstance(spec, dict):
                raise CapabilityError(f"effect {tag!r}: specification must be a dict")
            role = spec.get("role")
            if role not in self._effect_roles:
                raise CapabilityError(
                    f"effect {tag!r}: unregistered effect role {role!r} "
                    f"(registered: {sorted(self._effect_roles)})"
                )
            role_spec = self._effect_roles[role][0]
            try:
                expanded = [expand(f) for f in spec.get("fields", [])]
            except SchemaError as exc:
                raise CapabilityError(f"effect {tag!r}: invalid field shape: {exc}") from None
            role_spec.check_fields(f"effect {tag!r}", expanded)

        # Allow capabilities to enforce cross-field/cross-role constraints (e.g., send.deliver)
        for cap in self._caps.values():
            hook = getattr(cap, "validate_manifest", None)
            if callable(hook):
                hook(manifest)

    def check_all_causality(self, judge: ConformContext, segments: list[Segment]) -> None:
        """Run `check_causality` for every registered capability."""
        for cap in self._caps.values():
            cap.check_causality(judge, segments)

    def project_all_world(
        self, judge: ConformContext, segments: list[Segment]
    ) -> list[WorldEvent]:
        """Collect `project_world` events from every registered capability."""
        out: list[WorldEvent] = []
        for cap in self._caps.values():
            out.extend(cap.project_world(judge, segments))
        return out


def default_registry() -> CapabilityRegistry:
    """Return a fresh CapabilityRegistry pre-populated with the 5 built-in capabilities."""
    reg = CapabilityRegistry()
    for cap_cls in BUILTIN_CAPABILITIES:
        reg.register(cap_cls())
    return reg
