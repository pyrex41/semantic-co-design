"""Hegel schedule/fault generator and shrinker (re-export facade over tool.sim.hegel)."""
import tool.sim.hegel as _impl

__all__ = [name for name in dir(_impl) if not name.startswith("__")]
globals().update({name: getattr(_impl, name) for name in __all__})
