"""Application-specific capability and workload adapters."""

from .exchange_session import EXCHANGE_PROFILE, ExchangeSession, loopback_script

__all__ = ["EXCHANGE_PROFILE", "ExchangeSession", "loopback_script"]
