"""Freestanding WebAssembly ABI v2 linker and wasmtime runner.

Enforces zero WASM imports (no clock, no entropy, no I/O, no host functions),
verifies ``node_abi_version() == 2``, and exchanges linear-memory binary buffers
of the form:

    [fixed_words: int64[N] | byte_arena_len: uint64 | byte_arena: bytes]
"""
import os
from pathlib import Path
import struct
import subprocess

TEMPLATE_V2 = Path(__file__).with_name("abi_v2.c.in")

REQUIRED_EXPORTS = (
    "memory",
    "node_abi_version",
    "node_in",
    "node_out",
    "node_call",
    "node_failure",
)


class WasmImportError(ValueError):
    """Raised when a WASM module declares any host import."""


class WasmAbiError(ValueError):
    """Raised when a WASM module does not satisfy the ABI v2 export/version contract."""


class WasmTrap(Exception):
    """Raised when a WASM step or init traps with a non-zero failure code."""

    def __init__(self, code, message=None):
        self.code = code
        super().__init__(message or f"wasm trap (failure code {code})")


def render_abi_v2(step_body, slots=1, init_body="", init_slots=1, banks=""):
    """Fill `abi_v2.c.in` template markers and return freestanding C11 source."""
    out = TEMPLATE_V2.read_text()
    replacements = (
        ("/* SLOTS */", str(max(slots, 1))),
        ("/* INIT SLOTS */", str(max(init_slots, 1))),
        ("/* BANKS */", banks),
        ("/* PROGRAM */", step_body),
        ("/* INIT PROGRAM */", init_body),
    )
    for marker, text in replacements:
        if out.count(marker) != 1:
            raise AssertionError(f"missing or duplicate marker {marker}")
        out = out.replace(marker, text)
    return out


def link_v2(source, module, bracket_depth=8000, *, allow_undefined=False):
    """Compile freestanding C11 source to a zero-import wasm32-unknown-unknown module."""
    cmd = [
        os.environ.get("WASM_CLANG", "clang"),
        "--target=wasm32-unknown-unknown",
        "-std=c11",
        "-O2",
        "-ffreestanding",
        "-nostdlib",
        "-fno-builtin",
        f"-fbracket-depth={bracket_depth}",
        "-Wl,--no-entry",
        "-Wl,--strip-all",
    ]
    if allow_undefined:
        cmd.append("-Wl,--allow-undefined")
    cmd += ["-o", str(module), str(source)]
    subprocess.run(cmd, check=True, timeout=300)
    return Path(module)


class WasmV2:
    """A compiled ABI v2 step in a zero-import wasmtime instance."""

    def __init__(self, schema, module, stats=None):
        import wasmtime

        self.schema = schema
        self.module_path = Path(module)
        self.stats = stats
        self.wasmtime = wasmtime
        self.engine = wasmtime.Engine()
        self.module = wasmtime.Module.from_file(self.engine, str(module))
        if self.module.imports:
            names = [f"{imp.module}.{imp.name}" for imp in self.module.imports]
            raise WasmImportError(f"{module} has forbidden host imports: {names}")
        self.instantiate()

    def instantiate(self):
        self.store = self.wasmtime.Store(self.engine)
        exports = self.wasmtime.Instance(self.store, self.module, []).exports(self.store)
        missing = [name for name in REQUIRED_EXPORTS if name not in exports]
        if missing:
            raise WasmAbiError(f"{self.module_path} missing required ABI v2 exports: {missing}")
        self.memory = exports["memory"]
        abi_ver = exports["node_abi_version"](self.store)
        if abi_ver != 2:
            raise WasmAbiError(f"{self.module_path} reported ABI version {abi_ver}, expected 2")
        self.abi_version = abi_ver
        self.at_in = exports["node_in"](self.store)
        self.at_out = exports["node_out"](self.store)
        self.call = exports["node_call"]
        self.boot = exports.get("node_boot")
        self.failure = exports["node_failure"]

    def invoke(self, function, *args):
        try:
            return function(self.store, *args)
        except self.wasmtime.Trap:
            code = self.failure(self.store)
            self.instantiate()
            if code == 0:
                raise
            return -code

    def _read_out(self, written):
        word_bytes = 8 * written
        raw_words = self.memory.read(self.store, self.at_out, self.at_out + word_bytes)
        words = struct.unpack(f"<{written}q", raw_words) if written else ()
        raw_alen = self.memory.read(
            self.store, self.at_out + word_bytes, self.at_out + word_bytes + 8
        )
        (arena_len,) = struct.unpack("<Q", raw_alen)
        if arena_len:
            arena = bytes(
                self.memory.read(
                    self.store,
                    self.at_out + word_bytes + 8,
                    self.at_out + word_bytes + 8 + arena_len,
                )
            )
        else:
            arena = b""
        return words, arena

    def call_raw(self, words, arena=b""):
        """Write `[words | arena_len | arena]` to `wasm_in`, invoke `node_call`.

        Returns ``(written, out_words, out_arena)``. When the module traps or
        returns a negative error code, ``written < 0`` and ``out_words == ()``.
        """
        payload = struct.pack(f"<{len(words)}qQ", *words, len(arena)) + bytes(arena)
        self.memory.write(self.store, payload, self.at_in)
        written = self.invoke(self.call, len(words))
        if written < 0:
            return written, (), b""
        out_words, out_arena = self._read_out(written)
        return written, out_words, out_arena

    def init(self, node, nodes):
        """Invoke `node_boot(node, nodes)` and return `(state_words, state_arena)`."""
        if self.boot is None:
            raise WasmAbiError(f"{self.module_path} does not export node_boot")
        written = self.invoke(self.boot, node, nodes)
        if written < 0:
            raise WasmTrap(-written, f"init trapped for node {node} of {nodes} (code {-written})")
        if written != self.schema.state_width:
            raise WasmAbiError(
                f"init wrote {written} words, expected state_width={self.schema.state_width}"
            )
        state_words, state_arena = self._read_out(written)
        self.schema.decode_state_v2(state_words, state_arena)
        return state_words, state_arena

    def step(self, state, event):
        """Run one ABI v2 step.

        `state` is `(state_words, state_arena)`.
        Returns `((new_state_words, new_state_arena), effects)`.
        """
        state_words, state_arena = state
        in_words, in_arena = self.schema.encode_input_v2(state_words, state_arena, event)
        written, out_words, out_arena = self.call_raw(in_words, in_arena)
        if written < 0:
            raise WasmTrap(-written, f"step trapped with failure code {-written} on event {event!r}")
        return self.schema.decode_output_v2(out_words, out_arena)
