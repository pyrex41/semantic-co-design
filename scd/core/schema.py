"""Schema v2: node manifest shapes, symbol table, and ABI v1/v2 binary encoding.

Backward-compatible superset of ``tool/schema.py``. All v1 manifests (``"num"``,
``"sym"``, ``"bool"``, lists, ``{"capacity": N, "of": T}``) stay 100%
byte-compatible under ABI v1.

Schema v2 adds:
  - ``{"record": {"field": shape, ...}}``  (declaration-order struct, named encode/decode)
  - ``{"variant": {"tag": [shape, ...], ...}}``  (1-word tag + max-variant payload)
  - ``{"bytes": max_len}`` / ``{"str": max_len}``  (packed (offset:u32, len:u32) + byte arena)
  - ``{"map": {"key": K, "val": V, "capacity": N}}``  (static open-addressed hash table)
  - ``{"queue": {"of": T, "capacity": N}}``  (fixed-capacity ring buffer)
  - ``{"set": {"of": K, "capacity": N}}``  (map with unit value)
"""
from dataclasses import dataclass
import json
from pathlib import Path
import struct

LEAVES = ("num", "sym", "bool")
EVENT_ROLES = ("request", "recv", "disk-ack", "disk-read-result", "restart", "timer", "clock")
EFFECT_ROLES = ("output", "send", "disk-write", "disk-read", "timer-set", "timer-cancel",
                "clock-read")

MASK64 = (1 << 64) - 1
MAP_EMPTY = 0
MAP_OCCUPIED = 1
MAP_TOMBSTONE = 2


class SchemaError(ValueError):
    pass


def next_pow2(n):
    if n <= 1:
        return 1
    return 1 << (n - 1).bit_length()


def hash_words(words):
    """64-bit FNV-1a + splitmix64 finalizer over int64 words (matches abi_v2.c.in)."""
    h = 14695981039346656037
    for w in words:
        h ^= (w & MASK64)
        h = (h * 1099511628211) & MASK64
    h ^= (h >> 30)
    h = (h * 0xBF58476D1CE4E5B9) & MASK64
    h ^= (h >> 27)
    h = (h * 0x94D049BB133111EB) & MASK64
    h ^= (h >> 31)
    return h


def pack_slice(offset, length):
    """Pack (offset: u32, length: u32) into a non-negative int64 handle (< 2^61)."""
    if type(offset) is not int or type(length) is not int:
        raise SchemaError(f"slice handle components must be ints: ({offset!r}, {length!r})")
    if not (0 <= offset < (1 << 29)) or not (0 <= length < (1 << 32)):
        raise SchemaError(f"slice handle out of range: offset={offset}, length={length}")
    return (offset << 32) | length


def unpack_slice(handle):
    """Unpack an int64 slice handle into (offset: u32, length: u32)."""
    if type(handle) is not int or handle < 0:
        raise SchemaError(f"invalid slice handle: {handle!r}")
    return (handle >> 32) & 0xFFFFFFFF, handle & 0xFFFFFFFF


@dataclass(frozen=True)
class RecordShape:
    """Ordered record of named fields."""
    fields: dict  # field_name -> expanded shape (insertion-ordered)

    @property
    def field_names(self):
        return tuple(self.fields.keys())

    @property
    def offsets(self):
        out = {}
        off = 0
        for name, sub in self.fields.items():
            out[name] = off
            off += width(sub)
        return out

    @property
    def width(self):
        return sum(width(sub) for sub in self.fields.values())


@dataclass(frozen=True)
class VariantShape:
    """Tagged union: 1-word symbol tag + max-variant payload words."""
    cases: dict  # tag -> list of expanded field shapes

    @property
    def payload_width(self):
        return max((width(fields) for fields in self.cases.values()), default=0)

    @property
    def width(self):
        return 1 + self.payload_width


@dataclass(frozen=True)
class BytesShape:
    """Bounded byte slice stored in the ABI v2 byte arena."""
    max_len: int

    @property
    def width(self):
        return 1


@dataclass(frozen=True)
class StrShape:
    """Bounded UTF-8 string stored in the ABI v2 byte arena."""
    max_len: int

    @property
    def width(self):
        return 1


@dataclass(frozen=True)
class MapShape:
    """Bounded map lowered to a static-capacity open-addressed hash table."""
    key: object
    val: object
    capacity: int

    @property
    def slots(self):
        return max(2, next_pow2(2 * self.capacity))

    @property
    def key_width(self):
        return width(self.key)

    @property
    def val_width(self):
        return width(self.val)

    @property
    def slot_stride(self):
        return 1 + self.key_width + self.val_width

    @property
    def width(self):
        return 1 + self.slots * self.slot_stride


@dataclass(frozen=True)
class QueueShape:
    """Bounded FIFO queue lowered to a fixed-capacity ring buffer (head, len, items[N])."""
    of: object
    capacity: int

    @property
    def elem_width(self):
        return width(self.of)

    @property
    def width(self):
        return 2 + self.capacity * self.elem_width


@dataclass(frozen=True)
class SetShape:
    """Bounded set lowered as a hash map with unit value."""
    of: object
    capacity: int

    @property
    def slots(self):
        return max(2, next_pow2(2 * self.capacity))

    @property
    def elem_width(self):
        return width(self.of)

    @property
    def slot_stride(self):
        return 1 + self.elem_width

    @property
    def width(self):
        return 1 + self.slots * self.slot_stride


V2_SHAPES = (RecordShape, VariantShape, BytesShape, StrShape, MapShape, QueueShape, SetShape)


def expand(shape):
    """Expand a declared shape into leaf strings, lists, or Schema v2 shape nodes."""
    if shape in LEAVES:
        return shape
    if isinstance(shape, V2_SHAPES):
        return shape
    if isinstance(shape, list):
        return [expand(item) for item in shape]
    if isinstance(shape, dict):
        keys = set(shape)
        # v1 bounded fixed-size array
        if keys == {"capacity", "of"} and type(shape["capacity"]) is int and shape["capacity"] >= 0:
            return [expand(shape["of"]) for _ in range(shape["capacity"])]
        # v2 record
        if keys == {"record"} and isinstance(shape["record"], dict):
            fields = shape["record"]
            if not all(type(k) is str for k in fields):
                raise SchemaError(f"record field names must be strings: {shape!r}")
            return RecordShape({k: expand(v) for k, v in fields.items()})
        # v2 variant
        if keys == {"variant"} and isinstance(shape["variant"], dict) and shape["variant"]:
            cases = {}
            for tag, payload in shape["variant"].items():
                if type(tag) is not str or not isinstance(payload, list):
                    raise SchemaError(f"invalid variant case {tag!r}: {payload!r}")
                cases[tag] = [expand(item) for item in payload]
            return VariantShape(cases)
        # v2 bounded bytes / str
        if keys == {"bytes"} and type(shape["bytes"]) is int and shape["bytes"] >= 0:
            return BytesShape(shape["bytes"])
        if keys == {"str"} and type(shape["str"]) is int and shape["str"] >= 0:
            return StrShape(shape["str"])
        # v2 bounded map
        if keys == {"map"} and isinstance(shape["map"], dict):
            spec = shape["map"]
            if (set(spec) == {"key", "val", "capacity"}
                    and type(spec["capacity"]) is int and spec["capacity"] >= 1):
                return MapShape(expand(spec["key"]), expand(spec["val"]), spec["capacity"])
        # v2 bounded queue
        if keys == {"queue"} and isinstance(shape["queue"], dict):
            spec = shape["queue"]
            if (set(spec) == {"of", "capacity"}
                    and type(spec["capacity"]) is int and spec["capacity"] >= 1):
                return QueueShape(expand(spec["of"]), spec["capacity"])
        # v2 bounded set
        if keys == {"set"} and isinstance(shape["set"], dict):
            spec = shape["set"]
            if (set(spec) == {"of", "capacity"}
                    and type(spec["capacity"]) is int and spec["capacity"] >= 1):
                return SetShape(expand(spec["of"]), spec["capacity"])
    raise SchemaError(f"invalid shape {shape!r}")


def width(shape):
    """Number of int64 words occupied by an expanded shape."""
    if isinstance(shape, str):
        return 1
    if isinstance(shape, list):
        return sum(map(width, shape))
    if isinstance(shape, V2_SHAPES):
        return shape.width
    raise SchemaError(f"cannot compute width of {shape!r}")


def has_v2_shapes(shape):
    """Return True if an expanded shape contains any Schema v2 constructor."""
    if isinstance(shape, V2_SHAPES):
        return True
    if isinstance(shape, list):
        return any(has_v2_shapes(item) for item in shape)
    return False


def _collect_variant_tags(shape, out):
    """Collect all variant tag symbols declared anywhere inside `shape`."""
    if isinstance(shape, list):
        for item in shape:
            _collect_variant_tags(item, out)
    elif isinstance(shape, RecordShape):
        for sub in shape.fields.values():
            _collect_variant_tags(sub, out)
    elif isinstance(shape, VariantShape):
        for tag, fields in shape.cases.items():
            out.append(tag)
            for sub in fields:
                _collect_variant_tags(sub, out)
    elif isinstance(shape, MapShape):
        _collect_variant_tags(shape.key, out)
        _collect_variant_tags(shape.val, out)
    elif isinstance(shape, (QueueShape, SetShape)):
        _collect_variant_tags(shape.of, out)


class Kind:
    def __init__(self, tag, spec, roles):
        self.tag, self.role = tag, spec.get("role")
        if self.role not in roles:
            raise SchemaError(f"{tag}: role must be one of {roles}")
        self.fields = [expand(field) for field in spec.get("fields", [])]
        self.width = width(self.fields)
        self.deliver = spec.get("deliver")


class Schema:
    def __init__(self, manifest, directory=None):
        if not isinstance(manifest, dict):
            directory = Path(manifest).parent
            manifest = json.loads(Path(manifest).read_text())
        self.manifest, self.directory = manifest, Path(directory) if directory else None
        self.name = manifest["name"]
        self.step, self.init = manifest["step"], manifest["init"]
        self.state = expand(manifest["state"])
        self.events = {tag: Kind(tag, spec, EVENT_ROLES) for tag, spec in manifest["events"].items()}
        self.effects = {tag: Kind(tag, spec, EFFECT_ROLES)
                        for tag, spec in manifest["effects"].items()}
        self.max_effects = manifest["max_effects"]

        # ABI version selection: auto-select ABI 2 if any v2 shape is present or "abi": 2.
        uses_v2 = (has_v2_shapes(self.state)
                   or any(has_v2_shapes(k.fields) for k in self.events.values())
                   or any(has_v2_shapes(k.fields) for k in self.effects.values()))
        declared_abi = manifest.get("abi")
        if declared_abi is None:
            self.abi = 2 if uses_v2 else 1
        elif declared_abi == 1:
            if uses_v2:
                raise SchemaError("manifest declares abi=1 but uses Schema v2 shapes")
            self.abi = 1
        elif declared_abi == 2:
            self.abi = 2
        else:
            raise SchemaError(f"unsupported abi version {declared_abi!r}")

        # One table for every symbol that can be a runtime value. Codes start at 1 so that
        # zero padding is never a symbol.
        self.symbols = list(manifest.get("symbols", []))
        for tag in [*self.events, *self.effects]:
            if tag not in self.symbols:
                self.symbols.append(tag)
        variant_tags = []
        _collect_variant_tags(self.state, variant_tags)
        for kind in (*self.events.values(), *self.effects.values()):
            _collect_variant_tags(kind.fields, variant_tags)
        for tag in variant_tags:
            if tag not in self.symbols:
                self.symbols.append(tag)
        if len(set(self.symbols)) != len(self.symbols):
            raise SchemaError("duplicate symbol")
        self.code = {symbol: n + 1 for n, symbol in enumerate(self.symbols)}
        self.symbol = {n: symbol for symbol, n in self.code.items()}

        self.state_width = width(self.state)
        self.event_width = max((kind.width for kind in self.events.values()), default=0)
        self.effect_width = max((kind.width for kind in self.effects.values()), default=0)
        self.input_width = self.state_width + 1 + self.event_width
        self.output_capacity = self.state_width + 1 + self.max_effects * (1 + self.effect_width)
        self.roles = {}
        for kind in self.events.values():
            if kind.role in ("disk-ack", "disk-read-result", "restart", "timer", "clock"):
                if kind.role in self.roles:
                    raise SchemaError(f"two events with role {kind.role}")
                self.roles[kind.role] = kind
        for kind in self.effects.values():
            if kind.role == "send" and (kind.deliver not in self.events
                                         or self.events[kind.deliver].role != "recv"
                                         or self.events[kind.deliver].fields != kind.fields):
                raise SchemaError(f"{kind.tag}: deliver must name a recv event with the same fields")
        self.invariants = manifest.get("invariants", {})

    @property
    def source(self):
        return (self.directory / self.manifest["spec"]).read_text()

    # ---- values to and from integers (+ optional byte arena for ABI v2)

    def encode(self, value, shape, out=None, path="value", arena=None):
        out = [] if out is None else out
        if isinstance(shape, list):
            if not isinstance(value, (list, tuple)) or len(value) != len(shape):
                raise SchemaError(f"{path}: expected a list of {len(shape)}, got {value!r}")
            for n, (item, part) in enumerate(zip(value, shape)):
                self.encode(item, part, out, f"{path}[{n}]", arena)
        elif isinstance(shape, RecordShape):
            if isinstance(value, dict):
                if set(value.keys()) != set(shape.fields.keys()):
                    raise SchemaError(
                        f"{path}: record keys {sorted(value.keys())} != {list(shape.fields.keys())}"
                    )
                for fname, fshape in shape.fields.items():
                    self.encode(value[fname], fshape, out, f"{path}.{fname}", arena)
            elif isinstance(value, (list, tuple)) and len(value) == len(shape.fields):
                for (fname, fshape), item in zip(shape.fields.items(), value):
                    self.encode(item, fshape, out, f"{path}.{fname}", arena)
            else:
                raise SchemaError(f"{path}: expected record {list(shape.fields)}, got {value!r}")
        elif isinstance(shape, VariantShape):
            if not isinstance(value, (list, tuple)) or not value or value[0] not in shape.cases:
                raise SchemaError(
                    f"{path}: expected variant in {list(shape.cases)}, got {value!r}"
                )
            tag = value[0]
            fields = shape.cases[tag]
            if len(value) - 1 != len(fields):
                raise SchemaError(
                    f"{path}: variant {tag!r} expects {len(fields)} fields, got {len(value) - 1}"
                )
            out.append(self.code[tag])
            before = len(out)
            for n, (item, fshape) in enumerate(zip(value[1:], fields)):
                self.encode(item, fshape, out, f"{path}.{tag}[{n}]", arena)
            pad = shape.payload_width - (len(out) - before)
            out.extend([0] * pad)
        elif isinstance(shape, BytesShape):
            if arena is None:
                raise SchemaError(f"{path}: byte arena required to encode bytes")
            if not isinstance(value, (bytes, bytearray)):
                raise SchemaError(f"{path}: expected bytes, got {value!r}")
            raw = bytes(value)
            if len(raw) > shape.max_len:
                raise SchemaError(f"{path}: bytes length {len(raw)} exceeds max {shape.max_len}")
            offset = len(arena)
            arena.extend(raw)
            out.append(pack_slice(offset, len(raw)))
        elif isinstance(shape, StrShape):
            if arena is None:
                raise SchemaError(f"{path}: byte arena required to encode str")
            if type(value) is not str:
                raise SchemaError(f"{path}: expected str, got {value!r}")
            raw = value.encode("utf-8")
            if len(raw) > shape.max_len:
                raise SchemaError(f"{path}: str UTF-8 length {len(raw)} exceeds max {shape.max_len}")
            offset = len(arena)
            arena.extend(raw)
            out.append(pack_slice(offset, len(raw)))
        elif isinstance(shape, MapShape):
            self._encode_map(value, shape, out, path, arena)
        elif isinstance(shape, QueueShape):
            if not isinstance(value, (list, tuple)):
                raise SchemaError(f"{path}: expected queue list/tuple, got {value!r}")
            if len(value) > shape.capacity:
                raise SchemaError(
                    f"{path}: queue length {len(value)} exceeds capacity {shape.capacity}"
                )
            out.append(0)  # head
            out.append(len(value))
            for n, item in enumerate(value):
                self.encode(item, shape.of, out, f"{path}[{n}]", arena)
            out.extend([0] * ((shape.capacity - len(value)) * shape.elem_width))
        elif isinstance(shape, SetShape):
            self._encode_set(value, shape, out, path, arena)
        elif shape == "num" and type(value) is int and -2 ** 63 <= value < 2 ** 63:
            out.append(value)
        elif shape == "bool" and type(value) is bool:
            out.append(int(value))
        elif shape == "sym" and value in self.code and type(value) is str:
            out.append(self.code[value])
        else:
            raise SchemaError(f"{path}: {value!r} is not a declared {shape}")
        return out

    def _encode_map(self, value, shape, out, path, arena):
        if isinstance(value, dict):
            items = list(value.items())
        elif isinstance(value, (list, tuple)):
            items = []
            for n, entry in enumerate(value):
                if not isinstance(entry, (list, tuple)) or len(entry) != 2:
                    raise SchemaError(f"{path}[{n}]: expected (key, val) pair, got {entry!r}")
                items.append((entry[0], entry[1]))
        else:
            raise SchemaError(f"{path}: expected map dict or pair list, got {value!r}")
        if len(items) > shape.capacity:
            raise SchemaError(f"{path}: map length {len(items)} exceeds capacity {shape.capacity}")
        slots = shape.slots
        stride = shape.slot_stride
        kw = shape.key_width
        table = [0] * (1 + slots * stride)
        count = 0
        for n, (k, v) in enumerate(items):
            k_words = self.encode(k, shape.key, [], f"{path}.key[{n}]", arena)
            v_words = self.encode(v, shape.val, [], f"{path}.val[{n}]", arena)
            idx = hash_words(k_words) & (slots - 1)
            for _ in range(slots):
                base = 1 + idx * stride
                st = table[base]
                if st == MAP_EMPTY:
                    table[base] = MAP_OCCUPIED
                    table[base + 1 : base + 1 + kw] = k_words
                    table[base + 1 + kw : base + stride] = v_words
                    count += 1
                    break
                if st == MAP_OCCUPIED and table[base + 1 : base + 1 + kw] == k_words:
                    table[base + 1 + kw : base + stride] = v_words
                    break
                idx = (idx + 1) & (slots - 1)
            else:
                raise SchemaError(f"{path}: map hash table full")
        table[0] = count
        out.extend(table)

    def _encode_set(self, value, shape, out, path, arena):
        if not isinstance(value, (set, frozenset, list, tuple)):
            raise SchemaError(f"{path}: expected set/list/tuple, got {value!r}")
        items = list(value)
        slots = shape.slots
        stride = shape.slot_stride
        ew = shape.elem_width
        table = [0] * (1 + slots * stride)
        count = 0
        for n, item in enumerate(items):
            k_words = self.encode(item, shape.of, [], f"{path}[{n}]", arena)
            idx = hash_words(k_words) & (slots - 1)
            for _ in range(slots):
                base = 1 + idx * stride
                st = table[base]
                if st == MAP_EMPTY:
                    if count >= shape.capacity:
                        raise SchemaError(
                            f"{path}: set cardinality exceeds capacity {shape.capacity}"
                        )
                    table[base] = MAP_OCCUPIED
                    table[base + 1 : base + 1 + ew] = k_words
                    count += 1
                    break
                if st == MAP_OCCUPIED and table[base + 1 : base + 1 + ew] == k_words:
                    break
                idx = (idx + 1) & (slots - 1)
            else:
                raise SchemaError(f"{path}: set hash table full")
        table[0] = count
        out.extend(table)

    def decode(self, ints, shape, path="value", arena=b""):
        """Consume integers from the iterator `ints`."""
        if isinstance(shape, list):
            return tuple(self.decode(ints, part, f"{path}[{i}]", arena)
                         for i, part in enumerate(shape))
        if isinstance(shape, RecordShape):
            return {fname: self.decode(ints, fshape, f"{path}.{fname}", arena)
                    for fname, fshape in shape.fields.items()}
        if isinstance(shape, VariantShape):
            code = next(ints)
            tag = self.symbol.get(code)
            if tag not in shape.cases:
                raise SchemaError(f"{path}: {code} is not a declared variant tag in {list(shape.cases)}")
            fields = shape.cases[tag]
            values = tuple(self.decode(ints, fshape, f"{path}.{tag}[{i}]", arena)
                           for i, fshape in enumerate(fields))
            pad = shape.payload_width - width(fields)
            for _ in range(pad):
                next(ints)
            return (tag, *values)
        if isinstance(shape, BytesShape):
            handle = next(ints)
            offset, length = unpack_slice(handle)
            if length > shape.max_len:
                raise SchemaError(f"{path}: bytes length {length} exceeds max {shape.max_len}")
            if offset + length > len(arena):
                raise SchemaError(
                    f"{path}: bytes slice ({offset}, {length}) out of arena bounds ({len(arena)})"
                )
            return bytes(arena[offset : offset + length])
        if isinstance(shape, StrShape):
            handle = next(ints)
            offset, length = unpack_slice(handle)
            if length > shape.max_len:
                raise SchemaError(f"{path}: str length {length} exceeds max {shape.max_len}")
            if offset + length > len(arena):
                raise SchemaError(
                    f"{path}: str slice ({offset}, {length}) out of arena bounds ({len(arena)})"
                )
            try:
                return bytes(arena[offset : offset + length]).decode("utf-8")
            except UnicodeDecodeError as exc:
                raise SchemaError(f"{path}: invalid UTF-8 in str slice: {exc}") from None
        if isinstance(shape, MapShape):
            return self._decode_map(ints, shape, path, arena)
        if isinstance(shape, QueueShape):
            head = next(ints)
            length = next(ints)
            if not (0 <= head < shape.capacity) or not (0 <= length <= shape.capacity):
                raise SchemaError(
                    f"{path}: invalid queue header head={head}, len={length}, cap={shape.capacity}"
                )
            ew = shape.elem_width
            raw_slots = [[next(ints) for _ in range(ew)] for _ in range(shape.capacity)]
            result = []
            for i in range(length):
                idx = (head + i) % shape.capacity
                result.append(self.decode(iter(raw_slots[idx]), shape.of, f"{path}[{i}]", arena))
            return tuple(result)
        if isinstance(shape, SetShape):
            return self._decode_set(ints, shape, path, arena)
        n = next(ints)
        if shape == "num":
            return n
        if shape == "bool" and n in (0, 1):
            return bool(n)
        if shape == "sym" and n in self.symbol:
            return self.symbol[n]
        raise SchemaError(f"{path}: {n} is not a {shape}")

    def _decode_map(self, ints, shape, path, arena):
        count = next(ints)
        if not (0 <= count <= shape.capacity):
            raise SchemaError(f"{path}: invalid map count {count} (capacity {shape.capacity})")
        kw, vw = shape.key_width, shape.val_width
        entries = {}
        seen = 0
        for s in range(shape.slots):
            st = next(ints)
            k_raw = [next(ints) for _ in range(kw)]
            v_raw = [next(ints) for _ in range(vw)]
            if st == MAP_OCCUPIED:
                k = self.decode(iter(k_raw), shape.key, f"{path}.key[{s}]", arena)
                v = self.decode(iter(v_raw), shape.val, f"{path}.val[{s}]", arena)
                entries[k] = v
                seen += 1
            elif st not in (MAP_EMPTY, MAP_TOMBSTONE):
                raise SchemaError(f"{path}: corrupt map slot state {st}")
        if seen != count:
            raise SchemaError(f"{path}: map count mismatch (header={count}, live={seen})")
        return entries

    def _decode_set(self, ints, shape, path, arena):
        count = next(ints)
        if not (0 <= count <= shape.capacity):
            raise SchemaError(f"{path}: invalid set count {count} (capacity {shape.capacity})")
        ew = shape.elem_width
        items = []
        seen = 0
        for s in range(shape.slots):
            st = next(ints)
            e_raw = [next(ints) for _ in range(ew)]
            if st == MAP_OCCUPIED:
                items.append(self.decode(iter(e_raw), shape.of, f"{path}[{s}]", arena))
                seen += 1
            elif st not in (MAP_EMPTY, MAP_TOMBSTONE):
                raise SchemaError(f"{path}: corrupt set slot state {st}")
        if seen != count:
            raise SchemaError(f"{path}: set count mismatch (header={count}, live={seen})")
        return frozenset(items)

    def default(self, shape):
        if isinstance(shape, list):
            return tuple(self.default(part) for part in shape)
        if isinstance(shape, RecordShape):
            return {name: self.default(sub) for name, sub in shape.fields.items()}
        if isinstance(shape, VariantShape):
            first_tag = next(iter(shape.cases))
            return (first_tag, *(self.default(f) for f in shape.cases[first_tag]))
        if isinstance(shape, BytesShape):
            return b""
        if isinstance(shape, StrShape):
            return ""
        if isinstance(shape, MapShape):
            return {}
        if isinstance(shape, QueueShape):
            return ()
        if isinstance(shape, SetShape):
            return frozenset()
        return {"num": 0, "bool": False}.get(shape, self.symbols[0] if self.symbols else None)

    # ---- ABI v1 helpers (100% compatible with tool/schema.py)

    def encode_state(self, state):
        return tuple(self.encode(state, self.state, path="state"))

    def decode_state(self, ints):
        return self.decode(iter(ints), self.state, "state")

    def encode_input(self, state_ints, event):
        """The ABI v1 input vector: state leaves, event tag, event fields, zero padding."""
        kind = self.events.get(event[0])
        if kind is None:
            raise SchemaError(f"undeclared event {event!r}")
        row = [*state_ints, self.code[kind.tag]]
        self.encode(tuple(event[1:]), kind.fields, row, f"event {kind.tag}")
        return row + [0] * (self.input_width - len(row))

    def decode_output(self, ints):
        """The ABI v1 output vector: state leaves, effect count, then tag and fields per effect."""
        stream = iter(ints)
        state = tuple(next(stream) for _ in range(self.state_width))
        self.decode_state(state)
        effects = []
        for _ in range(next(stream)):
            tag = self.symbol.get(next(stream))
            if tag not in self.effects:
                raise SchemaError(f"undeclared effect code in output {list(ints)}")
            effects.append((tag, *self.decode(stream, self.effects[tag].fields, f"effect {tag}")))
        if next(stream, None) is not None:
            raise SchemaError("trailing output")
        return state, tuple(effects)

    # ---- ABI v2 helpers (fixed words + byte arena)

    def encode_state_v2(self, state):
        """Encode state to (state_words: tuple[int, ...], arena: bytes)."""
        arena = bytearray()
        words = self.encode(state, self.state, path="state", arena=arena)
        return tuple(words), bytes(arena)

    def decode_state_v2(self, words, arena=b""):
        """Decode state from (state_words, arena)."""
        return self.decode(iter(words), self.state, "state", arena)

    def encode_input_v2(self, state_words, state_arena, event):
        """Encode ABI v2 input to (input_words: list[int], combined_arena: bytes).

        `state_arena` stays at offset 0 so slice handles inside `state_words`
        remain valid without rewriting; event byte slices are appended after it.
        """
        kind = self.events.get(event[0])
        if kind is None:
            raise SchemaError(f"undeclared event {event!r}")
        arena = bytearray(state_arena)
        row = [*state_words, self.code[kind.tag]]
        self.encode(tuple(event[1:]), kind.fields, row, f"event {kind.tag}", arena=arena)
        row.extend([0] * (self.input_width - len(row)))
        return row, bytes(arena)

    def decode_output_v2(self, words, arena=b""):
        """Decode ABI v2 output from (output_words, arena) to ((state_words, arena), effects)."""
        stream = iter(words)
        state_words = tuple(next(stream) for _ in range(self.state_width))
        self.decode_state_v2(state_words, arena)
        effects = []
        for _ in range(next(stream)):
            tag = self.symbol.get(next(stream))
            if tag not in self.effects:
                raise SchemaError(f"undeclared effect code in output {list(words)}")
            effects.append((tag, *self.decode(stream, self.effects[tag].fields,
                                              f"effect {tag}", arena)))
        if next(stream, None) is not None:
            raise SchemaError("trailing output")
        return (state_words, bytes(arena)), tuple(effects)

    @staticmethod
    def pack_wire_v2(words, arena=b""):
        """Pack [fixed_words... | byte_arena_len (u64) | byte_arena...] little-endian."""
        return struct.pack(f"<{len(words)}qQ", *words, len(arena)) + bytes(arena)

    @staticmethod
    def unpack_wire_v2(buf, word_count):
        """Unpack [fixed_words... | byte_arena_len (u64) | byte_arena...] from bytes."""
        header_end = 8 * word_count + 8
        if len(buf) < header_end:
            raise SchemaError(f"wire buffer too short: {len(buf)} < {header_end}")
        words = struct.unpack_from(f"<{word_count}q", buf, 0)
        (arena_len,) = struct.unpack_from("<Q", buf, 8 * word_count)
        if len(buf) < header_end + arena_len:
            raise SchemaError(
                f"wire buffer arena truncated: {len(buf) - header_end} < {arena_len}"
            )
        arena = bytes(buf[header_end : header_end + arena_len])
        return words, arena
