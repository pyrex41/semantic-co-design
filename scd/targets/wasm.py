"""Zero-import wasm32 linker and wasmtime runner (re-export facade over tool.wasm)."""
import tool.wasm as _impl

__all__ = [name for name in dir(_impl) if not name.startswith("__")]
globals().update({name: getattr(_impl, name) for name in __all__})
