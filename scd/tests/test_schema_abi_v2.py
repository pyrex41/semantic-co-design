"""Comprehensive test suite and seeded negative controls ("teeth") for
Schema v2 (`scd/core/schema.py`) and Linear-Memory WASM ABI v2
(`scd/targets/abi_v2.c.in`, `scd/targets/wasm_v2.py`).

Run with:
    nix develop -c python3 -m scd.tests.test_schema_abi_v2
"""
from pathlib import Path
import subprocess
import tempfile
import unittest

from scd.core.schema import (
    BytesShape,
    MapShape,
    QueueShape,
    RecordShape,
    Schema,
    SchemaError,
    SetShape,
    StrShape,
    VariantShape,
    expand,
    pack_slice,
    unpack_slice,
    width,
)
from scd.targets.wasm_v2 import (
    WasmImportError,
    WasmTrap,
    WasmV2,
    link_v2,
    render_abi_v2,
)
from tool import schema as v1_schema

REPO = Path(__file__).resolve().parents[2]


class TestBackwardCompatibilityV1(unittest.TestCase):
    """100% backward compatibility on existing v1 manifests."""

    def _assert_identical_schema(self, manifest_path):
        old = v1_schema.Schema(manifest_path)
        new = Schema(manifest_path)
        self.assertEqual(new.abi, 1)
        self.assertEqual(new.state, old.state)
        self.assertEqual(new.symbols, old.symbols)
        self.assertEqual(new.code, old.code)
        self.assertEqual(new.symbol, old.symbol)
        self.assertEqual(new.state_width, old.state_width)
        self.assertEqual(new.event_width, old.event_width)
        self.assertEqual(new.effect_width, old.effect_width)
        self.assertEqual(new.input_width, old.input_width)
        self.assertEqual(new.output_capacity, old.output_capacity)
        self.assertEqual(new.default(new.state), old.default(old.state))
        return old, new

    def test_accepted_job_v1_compat(self):
        path = REPO / "tool/examples/accepted_job/node.json"
        old, new = self._assert_identical_schema(path)
        state = (
            (("stored", 7, 42), ("free", 0, 0)),
            ("idle", 0, 0, 0, 0),
        )
        old_s = old.encode_state(state)
        new_s = new.encode_state(state)
        self.assertEqual(new_s, old_s)
        self.assertEqual(new.decode_state(new_s), old.decode_state(old_s))

        ev = ("submit", 1, 7, 42)
        self.assertEqual(new.encode_input(new_s, ev), old.encode_input(old_s, ev))

        # Construct a synthetic output vector: state + 1 effect (reply 1 ok 42)
        out_vec = [*new_s, 1, new.code["reply"], 1, new.code["ok"], 42]
        self.assertEqual(new.decode_output(out_vec), old.decode_output(out_vec))

    def test_heartbeat_v1_compat(self):
        path = REPO / "tool/examples/heartbeat/node.json"
        old, new = self._assert_identical_schema(path)
        state = (10, 20, 30, 40)
        old_s = old.encode_state(state)
        new_s = new.encode_state(state)
        self.assertEqual(new_s, old_s)
        self.assertEqual(new.decode_state(new_s), old.decode_state(old_s))

        ev = ("pinged", 2, 99)
        self.assertEqual(new.encode_input(new_s, ev), old.encode_input(old_s, ev))

        out_vec = [*new_s, 1, new.code["report"], 1, 2, 3, 4]
        self.assertEqual(new.decode_output(out_vec), old.decode_output(out_vec))

    def test_abi_selection_rules(self):
        base = {
            "name": "t",
            "spec": "spec.shen",
            "step": "step",
            "init": "init",
            "symbols": ["a"],
            "state": ["num"],
            "events": {"req": {"role": "request", "fields": ["num"]}},
            "effects": {"out": {"role": "output", "fields": ["num"]}},
            "max_effects": 1,
        }
        self.assertEqual(Schema(base).abi, 1)
        self.assertEqual(Schema({**base, "abi": 2}).abi, 2)

        v2_manifest = {**base, "state": {"record": {"x": "num"}}}
        self.assertEqual(Schema(v2_manifest).abi, 2)
        with self.assertRaises(SchemaError):
            Schema({**v2_manifest, "abi": 1})


class TestSchemaV2Shapes(unittest.TestCase):
    """Roundtrip encode/decode for all Schema v2 constructors."""

    def _make_schema(self, state_shape, symbols=None):
        return Schema(
            {
                "name": "v2_test",
                "spec": "spec.shen",
                "step": "step",
                "init": "init",
                "symbols": symbols or ["buy", "sell", "active", "closed"],
                "state": state_shape,
                "events": {"req": {"role": "request", "fields": ["num"]}},
                "effects": {"out": {"role": "output", "fields": ["num"]}},
                "max_effects": 1,
            }
        )

    def test_record_order_offsets_and_roundtrip(self):
        shape = expand({"record": {"price": "num", "side": "sym", "filled": "bool"}})
        self.assertIsInstance(shape, RecordShape)
        self.assertEqual(shape.field_names, ("price", "side", "filled"))
        self.assertEqual(shape.offsets, {"price": 0, "side": 1, "filled": 2})
        self.assertEqual(width(shape), 3)

        schema = self._make_schema({"record": {"price": "num", "side": "sym", "filled": "bool"}})
        self.assertEqual(schema.abi, 2)
        val = {"price": 1050, "side": "buy", "filled": True}
        words, arena = schema.encode_state_v2(val)
        self.assertEqual(arena, b"")
        decoded = schema.decode_state_v2(words, arena)
        self.assertEqual(decoded, val)
        self.assertEqual(list(decoded.keys()), ["price", "side", "filled"])

        # Positional tuple encoding also works (Shen list compatibility)
        words_pos, _ = schema.encode_state_v2((1050, "buy", True))
        self.assertEqual(words_pos, words)

    def test_variant_tags_padding_and_roundtrip(self):
        shape = expand({"variant": {"idle": [], "writing": ["num", "num"], "done": ["bool"]}})
        self.assertIsInstance(shape, VariantShape)
        self.assertEqual(shape.payload_width, 2)
        self.assertEqual(shape.width, 3)

        schema = self._make_schema(
            {"variant": {"idle": [], "writing": ["num", "num"], "done": ["bool"]}}
        )
        # Variant tags are auto-registered in symbol table
        for tag in ("idle", "writing", "done"):
            self.assertIn(tag, schema.code)

        for val in [("idle",), ("writing", 7, 99), ("done", True)]:
            words, arena = schema.encode_state_v2(val)
            self.assertEqual(len(words), 3)
            self.assertEqual(schema.decode_state_v2(words, arena), val)

    def test_bytes_and_str_roundtrip_and_bounds(self):
        schema = self._make_schema(
            {"record": {"digest": {"bytes": 32}, "label": {"str": 16}}}
        )
        self.assertIsInstance(schema.state.fields["digest"], BytesShape)
        self.assertIsInstance(schema.state.fields["label"], StrShape)

        val = {"digest": b"\x00\xffhello\x01", "label": "caf\u00e9"}
        words, arena = schema.encode_state_v2(val)
        self.assertEqual(len(words), 2)
        self.assertEqual(schema.decode_state_v2(words, arena), val)

        # Wire packing roundtrip
        wire = schema.pack_wire_v2(words, arena)
        u_words, u_arena = schema.unpack_wire_v2(wire, len(words))
        self.assertEqual((u_words, u_arena), (words, arena))

        # Over max_len rejected
        with self.assertRaises(SchemaError):
            schema.encode_state_v2({"digest": b"x" * 33, "label": ""})
        with self.assertRaises(SchemaError):
            schema.encode_state_v2({"digest": b"", "label": "a" * 17})

        # Out-of-bounds slice handle rejected on decode
        bad_words = (pack_slice(100, 5), pack_slice(0, 0))
        with self.assertRaises(SchemaError):
            schema.decode_state_v2(bad_words, b"tiny")

    def test_map_roundtrip_and_capacity(self):
        schema = self._make_schema(
            {
                "map": {
                    "key": "num",
                    "val": {"record": {"status": "sym", "digest": {"bytes": 16}}},
                    "capacity": 4,
                }
            }
        )
        mshape = schema.state
        self.assertIsInstance(mshape, MapShape)
        self.assertEqual(mshape.slots, 8)  # next_pow2(2 * 4)

        val = {
            10: {"status": "active", "digest": b"aaa"},
            20: {"status": "closed", "digest": b"bbbbb"},
            30: {"status": "active", "digest": b""},
        }
        words, arena = schema.encode_state_v2(val)
        self.assertEqual(len(words), mshape.width)
        self.assertEqual(schema.decode_state_v2(words, arena), val)

        # Alist (pair list) encoding also works
        words_alist, arena_alist = schema.encode_state_v2(list(val.items()))
        self.assertEqual(schema.decode_state_v2(words_alist, arena_alist), val)

        # Over capacity rejected
        with self.assertRaises(SchemaError):
            schema.encode_state_v2({i: {"status": "active", "digest": b""} for i in range(5)})

    def test_queue_roundtrip_and_ring_wrap(self):
        schema = self._make_schema({"queue": {"of": "num", "capacity": 4}})
        self.assertIsInstance(schema.state, QueueShape)
        self.assertEqual(schema.state_width, 2 + 4)

        for q in [(), (10,), (1, 2, 3, 4)]:
            words, arena = schema.encode_state_v2(q)
            self.assertEqual(schema.decode_state_v2(words, arena), q)

        # Verify ring-buffer wraparound decode (head=3, len=3 -> indices 3, 0, 1)
        wrapped = (3, 3, 200, 300, 999, 100)
        self.assertEqual(schema.decode_state_v2(wrapped, b""), (100, 200, 300))

        with self.assertRaises(SchemaError):
            schema.encode_state_v2((1, 2, 3, 4, 5))

    def test_set_roundtrip_and_capacity(self):
        schema = self._make_schema({"set": {"of": "num", "capacity": 4}})
        self.assertIsInstance(schema.state, SetShape)
        self.assertEqual(schema.state.slots, 8)

        words, arena = schema.encode_state_v2({10, 20, 30})
        self.assertEqual(schema.decode_state_v2(words, arena), frozenset({10, 20, 30}))

        # Duplicates in input list are deduplicated cleanly
        words_dup, arena_dup = schema.encode_state_v2([10, 10, 20])
        self.assertEqual(schema.decode_state_v2(words_dup, arena_dup), frozenset({10, 20}))

        with self.assertRaises(SchemaError):
            schema.encode_state_v2({1, 2, 3, 4, 5})


# ---- Real ABI v2 WASM step: accepted_job with map<num, job_record, 64> + bytes digest ----

ACCEPTED_JOB_V2_MANIFEST = {
    "name": "accepted_job_v2",
    "abi": 2,
    "spec": "spec.shen",
    "step": "job.step",
    "init": "job.init",
    "symbols": ["stored", "ok", "conflict", "not_found", "updated", "deleted"],
    "state": {
        "map": {
            "key": "num",
            "val": {"record": {"status": "sym", "rev": "num", "digest": {"bytes": 32}}},
            "capacity": 64,
        }
    },
    "events": {
        "submit": {"role": "request", "fields": ["num", "num", {"bytes": 32}]},
        "lookup": {"role": "request", "fields": ["num", "num"]},
        "update": {"role": "request", "fields": ["num", "num", {"bytes": 32}]},
        "delete": {"role": "request", "fields": ["num", "num"]},
    },
    "effects": {
        "reply": {"role": "output", "fields": ["num", "sym", "num", {"bytes": 32}]},
    },
    "max_effects": 1,
}


def _accepted_job_v2_c(schema):
    """Build freestanding C11 ABI v2 source for accepted_job_v2."""
    m = schema.state
    assert isinstance(m, MapShape)
    c = schema.code
    banks = f"""
enum {{
    JOB_CAP = {m.capacity},
    JOB_SLOTS = {m.slots},
    JOB_KW = {m.key_width},
    JOB_VW = {m.val_width},
    JOB_WORDS = {m.width},
    SYM_STORED = {c['stored']},
    SYM_OK = {c['ok']},
    SYM_CONFLICT = {c['conflict']},
    SYM_NOT_FOUND = {c['not_found']},
    SYM_UPDATED = {c['updated']},
    SYM_DELETED = {c['deleted']},
    EV_SUBMIT = {c['submit']},
    EV_LOOKUP = {c['lookup']},
    EV_UPDATE = {c['update']},
    EV_DELETE = {c['delete']},
    EF_REPLY = {c['reply']}
}};
static int64_t work_table[JOB_WORDS];
"""
    init_body = """
    scd_map_t tbl;
    map_init(&tbl, work_table, JOB_CAP, JOB_SLOTS, JOB_KW, JOB_VW);
    for (uint32_t i = 0; i < JOB_WORDS; ++i) emit(work_table[i]);
"""
    step_body = """
    for (uint32_t i = 0; i < JOB_WORDS; ++i) work_table[i] = read_at(input, count, i);
    scd_map_t tbl;
    map_attach(&tbl, work_table, JOB_CAP, JOB_SLOTS, JOB_KW, JOB_VW);

    int64_t ev_tag = read_at(input, count, JOB_WORDS);
    int64_t req_id = read_at(input, count, JOB_WORDS + 1);
    int64_t job_key = read_at(input, count, JOB_WORDS + 2);

    int64_t reply_sym = SYM_OK;
    int64_t reply_rev = 0;
    int64_t reply_digest_in = 0;
    int32_t has_reply_digest = 0;

    if (ev_tag == EV_SUBMIT) {
        int64_t digest_h = read_at(input, count, JOB_WORDS + 3);
        int64_t existing[JOB_VW];
        if (map_get(&tbl, &job_key, existing)) {
            if (bytes_eq(existing[2], digest_h)) {
                reply_sym = SYM_OK;
                reply_rev = existing[1];
                reply_digest_in = existing[2];
                has_reply_digest = 1;
            } else {
                reply_sym = SYM_CONFLICT;
                reply_rev = existing[1];
                reply_digest_in = existing[2];
                has_reply_digest = 1;
            }
        } else {
            int64_t rec[JOB_VW] = {SYM_STORED, 1, digest_h};
            map_put(&tbl, &job_key, rec);
            reply_sym = SYM_OK;
            reply_rev = 1;
            reply_digest_in = digest_h;
            has_reply_digest = 1;
        }
    } else if (ev_tag == EV_LOOKUP) {
        int64_t existing[JOB_VW];
        if (map_get(&tbl, &job_key, existing)) {
            reply_sym = SYM_OK;
            reply_rev = existing[1];
            reply_digest_in = existing[2];
            has_reply_digest = 1;
        } else {
            reply_sym = SYM_NOT_FOUND;
        }
    } else if (ev_tag == EV_UPDATE) {
        int64_t new_digest_h = read_at(input, count, JOB_WORDS + 3);
        int64_t existing[JOB_VW];
        if (map_get(&tbl, &job_key, existing)) {
            int64_t next_rev = op_add(existing[1], 1);
            int64_t rec[JOB_VW] = {SYM_STORED, next_rev, new_digest_h};
            map_put(&tbl, &job_key, rec);
            reply_sym = SYM_UPDATED;
            reply_rev = next_rev;
            reply_digest_in = new_digest_h;
            has_reply_digest = 1;
        } else {
            reply_sym = SYM_NOT_FOUND;
        }
    } else if (ev_tag == EV_DELETE) {
        if (map_del(&tbl, &job_key)) {
            reply_sym = SYM_DELETED;
        } else {
            reply_sym = SYM_NOT_FOUND;
        }
    } else {
        TRAP();
    }

    /* Compact live byte slices from `in_arena` into `out_arena`. */
    uint32_t stride = map_stride(JOB_KW, JOB_VW);
    for (uint32_t s = 0; s < JOB_SLOTS; ++s) {
        int64_t *slot = work_table + 1u + s * stride;
        if (slot[0] == MAP_OCCUPIED) {
            slot[1u + JOB_KW + 2u] = bytes_copy_in(slot[1u + JOB_KW + 2u], 32u);
        }
    }
    int64_t reply_digest_out = has_reply_digest
        ? bytes_copy_in(reply_digest_in, 32u)
        : bytes_write(NULL, 0u, 32u);

    for (uint32_t i = 0; i < JOB_WORDS; ++i) emit(work_table[i]);
    emit(1); /* 1 effect */
    emit(EF_REPLY);
    emit(req_id);
    emit(reply_sym);
    emit(reply_rev);
    emit(reply_digest_out);
"""
    return render_abi_v2(step_body, slots=4, init_body=init_body, init_slots=2, banks=banks)


class TestWasmV2EndToEnd(unittest.TestCase):
    """Compile and execute a real Schema v2 / ABI v2 step in freestanding wasmtime."""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.schema = Schema(ACCEPTED_JOB_V2_MANIFEST)
        c_path = Path(cls.tmpdir.name) / "accepted_job_v2.c"
        wasm_path = Path(cls.tmpdir.name) / "accepted_job_v2.wasm"
        c_path.write_text(_accepted_job_v2_c(cls.schema))
        link_v2(c_path, wasm_path)
        cls.wasm = WasmV2(cls.schema, wasm_path)

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def test_abi_version_and_zero_imports(self):
        self.assertEqual(self.wasm.abi_version, 2)
        self.assertEqual(len(self.wasm.module.imports), 0)

    def test_map_insert_idempotent_conflict_update_delete(self):
        st = self.wasm.init(0, 1)
        self.assertEqual(self.schema.decode_state_v2(*st), {})

        # 1. Submit key 101 with digest A
        d1 = b"sha256:job101-v1"
        st, effs = self.wasm.step(st, ("submit", 1, 101, d1))
        self.assertEqual(effs, (("reply", 1, "ok", 1, d1),))

        # 2. Idempotent re-submit with same digest -> ok (bytes_eq == 1)
        st, effs = self.wasm.step(st, ("submit", 2, 101, d1))
        self.assertEqual(effs, (("reply", 2, "ok", 1, d1),))

        # 3. Conflicting submit with different digest -> conflict (bytes_eq == 0)
        d_bad = b"sha256:job101-WRONG"
        st, effs = self.wasm.step(st, ("submit", 3, 101, d_bad))
        self.assertEqual(effs, (("reply", 3, "conflict", 1, d1),))

        # 4. Lookup existing and missing keys
        st, effs = self.wasm.step(st, ("lookup", 4, 101))
        self.assertEqual(effs, (("reply", 4, "ok", 1, d1),))
        st, effs = self.wasm.step(st, ("lookup", 5, 999))
        self.assertEqual(effs, (("reply", 5, "not_found", 0, b""),))

        # 5. Update key 101 -> rev 2, new digest
        d2 = b"sha256:job101-v2-updated"
        st, effs = self.wasm.step(st, ("update", 6, 101, d2))
        self.assertEqual(effs, (("reply", 6, "updated", 2, d2),))
        decoded = self.schema.decode_state_v2(*st)
        self.assertEqual(decoded[101], {"status": "stored", "rev": 2, "digest": d2})

        # 6. Delete key 101 -> tombstone; lookup -> not_found; re-insert works
        st, effs = self.wasm.step(st, ("delete", 7, 101))
        self.assertEqual(effs, (("reply", 7, "deleted", 0, b""),))
        st, effs = self.wasm.step(st, ("lookup", 8, 101))
        self.assertEqual(effs, (("reply", 8, "not_found", 0, b""),))

        d3 = b"sha256:job101-reborn"
        st, effs = self.wasm.step(st, ("submit", 9, 101, d3))
        self.assertEqual(effs, (("reply", 9, "ok", 1, d3),))

    def test_fill_to_capacity_64_and_overflow_tooth(self):
        """Fill all 64 slots cleanly, then verify inserting key #65 traps (Tooth 3)."""
        st = self.wasm.init(0, 1)
        for k in range(64):
            dig = f"job-{k:03d}".encode()
            st, effs = self.wasm.step(st, ("submit", k, k, dig))
            self.assertEqual(effs, (("reply", k, "ok", 1, dig),))

        # Verify all 64 keys are retrievable
        decoded = self.schema.decode_state_v2(*st)
        self.assertEqual(len(decoded), 64)
        for k in range(64):
            self.assertEqual(decoded[k]["digest"], f"job-{k:03d}".encode())

        # Updating an existing key at full capacity must still succeed
        st, effs = self.wasm.step(st, ("update", 100, 0, b"updated-at-full"))
        self.assertEqual(effs, (("reply", 100, "updated", 2, b"updated-at-full"),))

        # TOOTH 3: Inserting a 65th distinct key past capacity=64 MUST trap with code 6!
        with self.assertRaises(WasmTrap) as ctx:
            self.wasm.step(st, ("submit", 101, 64, b"overflow"))
        self.assertEqual(ctx.exception.code, 6)

        # Instance recovers cleanly after trap
        st, effs = self.wasm.step(st, ("lookup", 102, 0))
        self.assertEqual(effs, (("reply", 102, "ok", 2, b"updated-at-full"),))

    def test_python_encoded_map_lookup_in_wasm_hash_parity(self):
        """Python Schema.encode_state_v2 and C map_hash produce bit-exact slot layouts."""
        pre = {
            7: {"status": "stored", "rev": 3, "digest": b"from-python-7"},
            42: {"status": "stored", "rev": 9, "digest": b"from-python-42"},
            999999: {"status": "stored", "rev": 1, "digest": b"big-key"},
        }
        st = self.schema.encode_state_v2(pre)
        for req_id, (k, rec) in enumerate(pre.items(), start=1):
            st, effs = self.wasm.step(st, ("lookup", req_id, k))
            self.assertEqual(effs, (("reply", req_id, "ok", rec["rev"], rec["digest"]),))


class TestTeethNegativeControls(unittest.TestCase):
    """Seeded negative controls ("teeth") that MUST fail."""

    def test_tooth_host_import_refused(self):
        """Tooth 1: A scratch C file with `extern int host_now(void);` MUST be refused."""
        manifest = {
            "name": "import_tooth",
            "abi": 2,
            "spec": "spec.shen",
            "step": "step",
            "init": "init",
            "symbols": [],
            "state": ["num"],
            "events": {"tick": {"role": "request", "fields": []}},
            "effects": {},
            "max_effects": 0,
        }
        schema = Schema(manifest)
        c_src = render_abi_v2(
            step_body="""
                int64_t now = (int64_t)host_now();
                emit(now);
                emit(0);
            """,
            init_body="emit(0);",
            banks="extern int host_now(void);",
        )
        with tempfile.TemporaryDirectory() as tmp:
            c_path = Path(tmp) / "host_import.c"
            wasm_path = Path(tmp) / "host_import.wasm"
            c_path.write_text(c_src)

            # (a) Default strict linker refuses undefined host imports at link time
            with self.assertRaises(subprocess.CalledProcessError):
                link_v2(c_path, wasm_path, allow_undefined=False)

            # (b) Even if a .wasm is linked with --allow-undefined, WasmV2 MUST refuse it!
            link_v2(c_path, wasm_path, allow_undefined=True)
            with self.assertRaises(WasmImportError) as ctx:
                WasmV2(schema, wasm_path)
            self.assertIn("host_now", str(ctx.exception))

    def test_tooth_oob_byte_slice_read_and_write_trap(self):
        """Tooth 2: Out-of-bounds byte slice read/write MUST trap with non-zero code (5)."""
        manifest = {
            "name": "oob_bytes_tooth",
            "abi": 2,
            "spec": "spec.shen",
            "step": "step",
            "init": "init",
            "symbols": [],
            "state": ["num"],
            "events": {
                "ok_echo": {"role": "request", "fields": [{"bytes": 16}]},
                "oob_read": {"role": "request", "fields": ["num"]},
                "oob_read_at": {"role": "request", "fields": [{"bytes": 16}]},
                "oob_write": {"role": "request", "fields": ["num"]},
            },
            "effects": {
                "out": {"role": "output", "fields": [{"bytes": 16}]},
            },
            "max_effects": 1,
        }
        schema = Schema(manifest)
        c = schema.code
        c_src = render_abi_v2(
            banks=f"""
enum {{
    EV_OK = {c['ok_echo']},
    EV_OOB_READ = {c['oob_read']},
    EV_OOB_READ_AT = {c['oob_read_at']},
    EV_OOB_WRITE = {c['oob_write']},
    EF_OUT = {c['out']}
}};
""",
            init_body="emit(0);",
            step_body="""
                int64_t st = read_at(input, count, 0);
                int64_t tag = read_at(input, count, 1);
                int64_t arg = read_at(input, count, 2);
                if (tag == EV_OK) {
                    int64_t h = bytes_copy_in(arg, 16u);
                    emit(st + 1);
                    emit(1);
                    emit(EF_OUT);
                    emit(h);
                } else if (tag == EV_OOB_READ) {
                    /* Crafted handle pointing past in_arena_len */
                    uint8_t buf[16];
                    int64_t bad_h = slice_pack((uint32_t)arg, 8u);
                    (void)bytes_read(bad_h, buf, 16u);
                    emit(st);
                    emit(0);
                } else if (tag == EV_OOB_READ_AT) {
                    /* Read byte at index == len (1 byte past end of slice) */
                    uint32_t len = slice_len(arg);
                    (void)bytes_read_at(arg, len);
                    emit(st);
                    emit(0);
                } else if (tag == EV_OOB_WRITE) {
                    /* Attempt to write `arg` bytes (> max_len=16) */
                    uint8_t buf[32] = {0};
                    (void)bytes_write(buf, (uint32_t)arg, 16u);
                    emit(st);
                    emit(0);
                } else {
                    TRAP();
                }
            """,
        )
        with tempfile.TemporaryDirectory() as tmp:
            c_path = Path(tmp) / "oob_bytes.c"
            wasm_path = Path(tmp) / "oob_bytes.wasm"
            c_path.write_text(c_src)
            link_v2(c_path, wasm_path)
            wasm = WasmV2(schema, wasm_path)

            st = wasm.init(0, 1)
            # Valid call succeeds
            st, effs = wasm.step(st, ("ok_echo", b"hello"))
            self.assertEqual(effs, (("out", b"hello"),))

            # OOB slice read past in_arena_len -> trap code 5
            with self.assertRaises(WasmTrap) as ctx:
                wasm.step(st, ("oob_read", 100))
            self.assertEqual(ctx.exception.code, 5)

            # OOB byte read_at(idx == len) -> trap code 5
            with self.assertRaises(WasmTrap) as ctx:
                wasm.step(st, ("oob_read_at", b"abc"))
            self.assertEqual(ctx.exception.code, 5)

            # OOB byte write (len=20 > max_len=16) -> trap code 5
            with self.assertRaises(WasmTrap) as ctx:
                wasm.step(st, ("oob_write", 20))
            self.assertEqual(ctx.exception.code, 5)

            # Runner recovered cleanly after all traps
            st, effs = wasm.step(st, ("ok_echo", b"still-alive"))
            self.assertEqual(effs, (("out", b"still-alive"),))


if __name__ == "__main__":
    unittest.main(verbosity=2)
