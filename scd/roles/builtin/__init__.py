"""Built-in capabilities for `scd` (`disk`, `net`, `timer`, `clock`, `output`)."""
from __future__ import annotations

from .clock import ClockCapability
from .disk import DiskCapability
from .net import NetCapability
from .output import OutputCapability
from .timer import TimerCapability

BUILTIN_CAPABILITIES = (
    DiskCapability,
    NetCapability,
    TimerCapability,
    ClockCapability,
    OutputCapability,
)

__all__ = [
    "BUILTIN_CAPABILITIES",
    "ClockCapability",
    "DiskCapability",
    "NetCapability",
    "OutputCapability",
    "TimerCapability",
]
