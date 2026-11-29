"""Tests and seeded negative controls ("teeth") for `scd.core.ir` and `scd.core.report`.

Run via:
    nix develop -c python3 -m scd.tests.test_ir_report
"""

import json
import os
from pathlib import Path
import random
import re
import shutil
import statistics
import subprocess
import tempfile
import unittest

from examples.decoder.decoder import decode, frame
from scd.core.ir import analyze_banks, generate as scd_generate, ir_stats
from scd.core.report import (
    REPORT_FORMAT,
    ReceiptVerificationError,
    build_report,
    load_report,
    verify_receipt,
    write_report,
)
from specializer.backend import generate as legacy_generate

ROOT = Path(__file__).resolve().parents[2]
TIMER_C = ROOT / "benchmarks" / "direct" / "timer.c"
EXAMPLES = ("vm", "decoder", "railway", "query")

UNCONDITIONAL_FULL_CLEAR_RE = re.compile(r"memset\s*\(\s*bank_\d+\s*,\s*0\s*,\s*sizeof\s+bank_\d+\s*\)")


def assert_no_unconditional_full_clear(c_source: str) -> None:
    """Assert that generated C does not unconditionally zero a full 65536-word bank."""
    match = UNCONDITIONAL_FULL_CLEAR_RE.search(c_source)
    if match:
        raise AssertionError(f"found unconditional full-bank clear: {match.group(0)!r}")


def _compile_c(c_source: str, out_bin: Path, tmp_dir: Path, name: str) -> Path:
    src = tmp_dir / f"{name}.c"
    src.write_text(c_source, encoding="utf-8")
    proc = subprocess.run(
        [
            "clang",
            "-std=c11",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Wno-unused-function",
            "-Wno-unused-variable",
            "-Werror",
            str(src),
            "-o",
            str(out_bin),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"clang failed for {name}:\n{proc.stderr}")
    return out_bin


def _run_rows(binary: Path, rows: list[list[int]]) -> list[list[int]]:
    stdin_text = "".join(" ".join(str(x) for x in r) + "\n" for r in rows)
    proc = subprocess.run(
        [str(binary)],
        input=stdin_text,
        check=True,
        capture_output=True,
        text=True,
    )
    lines = proc.stdout.splitlines()
    return [[int(tok) for tok in line.split()] if line.strip() else [] for line in lines]


def _encoded_chunks(chunks: list[list[int]]) -> list[int]:
    return [v for chunk in chunks for v in [len(chunk), *chunk]]


def _build_decoder_corpus(count: int = 1024, seed: int = 2026) -> tuple[list[int], list[list[int]]]:
    grammar = json.loads((ROOT / "examples" / "decoder" / "grammar.json").read_text())
    rng = random.Random(seed)
    rows = []
    for i in range(count):
        kind = i % 5
        if kind == 0:
            # Valid multi-frame stream with 0..32 byte payload split across two chunks
            plen = rng.randint(0, 32)
            payload = [rng.randint(0, 255) for _ in range(plen)]
            msg_type = rng.choice([1, 2])
            pkt = frame(grammar, msg_type, payload)
            cut = rng.randint(0, len(pkt))
            rows.append(_encoded_chunks([pkt[:cut], pkt[cut:]]))
        elif kind == 1:
            # Two back-to-back valid frames
            p1 = [rng.randint(0, 255) for _ in range(rng.randint(0, 16))]
            p2 = [rng.randint(0, 255) for _ in range(rng.randint(0, 32))]
            pkt = frame(grammar, 1, p1) + frame(grammar, 2, p2)
            rows.append(_encoded_chunks([pkt]))
        elif kind == 2:
            # Bad checksum
            payload = [rng.randint(0, 255) for _ in range(rng.randint(1, 16))]
            pkt = frame(grammar, 1, payload)
            pkt[-1] = (pkt[-1] + 1) % 256
            rows.append(_encoded_chunks([pkt]))
        elif kind == 3:
            # Bad magic
            rows.append(_encoded_chunks([[0, 1, 2, 3]]))
        else:
            # Empty chunks + valid small frame
            pkt = frame(grammar, 2, [1, 2, 3, 4])
            rows.append(_encoded_chunks([[], pkt[:3], [], pkt[3:]]))
    return grammar, rows


def _time_kernel(c_source: str, rows: list[list[int]], tmp_dir: Path, name: str, trials: int = 5):
    kernel_c = tmp_dir / f"{name}_kernel.c"
    kernel_c.write_text(c_source, encoding="utf-8")
    bin_path = tmp_dir / f"{name}_timer"
    subprocess.run(
        [
            "clang",
            "-std=c11",
            "-O2",
            f'-DKERNEL="{kernel_c}"',
            str(TIMER_C),
            "-o",
            str(bin_path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    cap = max(256, max(len(r) * 4 for r in rows))
    payload = [f"{len(rows)}\n"]
    for r in rows:
        payload.append(f"{len(r)} {cap}\n")
        if r:
            payload.append(" ".join(str(x) for x in r) + "\n")
    stdin_text = "".join(payload)

    us_per_row = []
    outputs = None
    for _ in range(trials):
        proc = subprocess.run(
            [str(bin_path)],
            input=stdin_text,
            check=True,
            capture_output=True,
            text=True,
        )
        lines = proc.stdout.splitlines()
        elapsed_s = float(lines[0])
        us_per_row.append((elapsed_s / len(rows)) * 1e6)
        parsed = [[int(t) for t in ln.split()] if ln.strip() else [] for ln in lines[1:]]
        if outputs is None:
            outputs = parsed
        else:
            assert outputs == parsed, "non-deterministic kernel output across trials"
    return statistics.median(us_per_row), outputs


class TestLiveScratchBounds(unittest.TestCase):
    def test_analyze_banks_static_and_hwm_patterns(self):
        # Read-only bank -> static bound 0 (no reset emitted)
        ro_prog = ["seq", ["emit", ["get", 0, ["var", 0]]]]
        self.assertEqual(analyze_banks(ro_prog), {0: {"mode": "static", "bound": 0}})
        ro_c = scd_generate(ro_prog)
        self.assertNotIn("memset(bank_0", ro_c)

        # Constant index writes -> static bound max_idx + 1
        const_prog = ["seq", ["put", 0, 0, 11], ["put", 0, 5, 22], ["emit", ["get", 0, 5]]]
        self.assertEqual(analyze_banks(const_prog), {0: {"mode": "static", "bound": 6}})
        const_c = scd_generate(const_prog)
        self.assertIn("memset(bank_0, 0, (size_t)6 * sizeof(int64_t));", const_c)
        assert_no_unconditional_full_clear(const_c)

        # Modulo-bounded writes -> static bound modulus
        mod_prog = ["seq", ["put", 2, ["mod", ["at", 0], 16], 99], ["emit", ["get", 2, 0]]]
        self.assertEqual(analyze_banks(mod_prog), {2: {"mode": "static", "bound": 16}})
        mod_c = scd_generate(mod_prog)
        self.assertIn("memset(bank_2, 0, (size_t)16 * sizeof(int64_t));", mod_c)

        # Loop-bounded writes: while (var 0 < 12) { put 1 (var 0) ...; set 0 (var 0 + 1) }
        loop_prog = [
            "seq",
            ["set", 0, 0],
            [
                "while",
                ["lt", ["var", 0], 12],
                ["seq", ["put", 1, ["var", 0], 7], ["set", 0, ["add", ["var", 0], 1]]],
            ],
            ["emit", ["get", 1, 11]],
        ]
        self.assertEqual(analyze_banks(loop_prog), {1: {"mode": "static", "bound": 12}})

        # Clamped if-branch (else of 7 < var 0 => var 0 <= 7 => bound 8)
        clamp_prog = [
            "seq",
            ["set", 0, ["at", 0]],
            ["if", ["lt", 7, ["var", 0]], ["seq"], ["put", 0, ["var", 0], 42]],
            ["emit", ["get", 0, 0]],
        ]
        self.assertEqual(analyze_banks(clamp_prog), {0: {"mode": "static", "bound": 8}})

        # Unbounded write -> hwm mode by default; full mode when allow_hwm=False / force_full=True
        unbounded_prog = ["seq", ["put", 0, ["at", 0], ["at", 1]], ["emit", ["get", 0, ["at", 2]]]]
        self.assertEqual(analyze_banks(unbounded_prog), {0: {"mode": "hwm", "bound": None}})
        self.assertEqual(
            analyze_banks(unbounded_prog, allow_hwm=False), {0: {"mode": "full", "bound": None}}
        )
        self.assertEqual(
            analyze_banks(const_prog, force_full=True), {0: {"mode": "full", "bound": None}}
        )

    def test_hwm_cross_row_zero_isolation(self):
        """Row 1 dirties arbitrary high indices; Row 2 reads them without writing and MUST see 0."""
        prog = [
            "seq",
            # If input[0] == 1: write input[2] at bank_0[input[1]]
            ["if", ["eq", ["at", 0], 1], ["put", 0, ["at", 1], ["at", 2]], ["seq"]],
            # Always emit bank_0[input[1]]
            ["emit", ["get", 0, ["at", 1]]],
        ]
        self.assertEqual(analyze_banks(prog), {0: {"mode": "hwm", "bound": None}})
        rows = [
            [1, 0, 111],
            [0, 0, 0],     # must be cleared -> 0
            [1, 500, 999],
            [0, 500, 0],   # must be cleared -> 0
            [0, 250, 0],   # untouched -> 0
            [1, 10, 42],
            [0, 10, 0],    # must be cleared -> 0
        ]
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            scd_bin = _compile_c(scd_generate(prog), td_p / "scd_iso", td_p, "scd_iso")
            leg_bin = _compile_c(legacy_generate(prog), td_p / "leg_iso", td_p, "leg_iso")
            scd_out = _run_rows(scd_bin, rows)
            leg_out = _run_rows(leg_bin, rows)
            self.assertEqual(scd_out, leg_out)
            self.assertEqual(scd_out, [[111], [0], [999], [0], [0], [42], [0]])

    def test_all_four_example_residuals_match_legacy_backend(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            for name in EXAMPLES:
                ex_dir = ROOT / "examples" / name
                prog = json.loads((ex_dir / "residual" / "program.json").read_text())
                rt = json.loads((ex_dir / "runtime.json").read_text())
                rows = [rt["input"]]

                if name == "decoder":
                    grammar, extra_rows = _build_decoder_corpus(count=64, seed=7)
                    rows.extend(extra_rows)
                    expected_oracle = [rt["output"]] + [decode(grammar, r) for r in extra_rows]
                else:
                    expected_oracle = [rt["output"]]

                scd_c = scd_generate(prog)
                leg_c = legacy_generate(prog)
                assert_no_unconditional_full_clear(scd_c)

                scd_bin = _compile_c(scd_c, td_p / f"{name}_scd", td_p, f"{name}_scd")
                leg_bin = _compile_c(leg_c, td_p / f"{name}_leg", td_p, f"{name}_leg")

                scd_out = _run_rows(scd_bin, rows)
                leg_out = _run_rows(leg_bin, rows)
                self.assertEqual(scd_out, leg_out, f"{name}: scd output differs from legacy backend")
                self.assertEqual(scd_out, expected_oracle, f"{name}: output differs from oracle")

    def test_decoder_no_full_clear_speedup_and_teeth(self):
        prog = json.loads((ROOT / "examples" / "decoder" / "residual" / "program.json").read_text())
        analysis = analyze_banks(prog)
        self.assertEqual(analysis, {0: {"mode": "hwm", "bound": None}})

        scd_c = scd_generate(prog)
        leg_c = legacy_generate(prog)

        # Positive assertion: optimized C must not have unconditional 65536-word clear
        assert_no_unconditional_full_clear(scd_c)
        self.assertIn("bank_0_hwm", scd_c)

        # TEETH (must fail): forced full-clear mutant MUST fail the live-bounds assertion
        mutant_c = scd_generate(prog, force_full=True)
        with self.assertRaises(AssertionError):
            assert_no_unconditional_full_clear(mutant_c)
        # Legacy backend also fails the live-bounds assertion (confirming the check has real teeth)
        with self.assertRaises(AssertionError):
            assert_no_unconditional_full_clear(leg_c)

        # Measure per-row speedup on 1024 decoder rows & verify identical outputs
        grammar, rows = _build_decoder_corpus(count=1024, seed=2026)
        oracle = [decode(grammar, r) for r in rows]
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            scd_us, scd_out = _time_kernel(scd_c, rows, td_p, "decoder_scd", trials=5)
            leg_us, leg_out = _time_kernel(leg_c, rows, td_p, "decoder_leg", trials=5)

        self.assertEqual(scd_out, leg_out)
        self.assertEqual(scd_out, oracle)
        speedup = leg_us / scd_us if scd_us > 0 else float("inf")
        print(
            f"\n[benchmark] decoder (1024 rows, median of 5 trials): "
            f"legacy={leg_us:.4f} us/row, scd_hwm={scd_us:.4f} us/row, speedup={speedup:.1f}x"
        )
        self.assertGreater(
            speedup,
            5.0,
            f"expected >5x speedup from live scratch bounds, got {speedup:.2f}x",
        )


class TestSpecializationReportAndReceipt(unittest.TestCase):
    def test_report_build_and_verify_on_real_manifest(self):
        prog = json.loads((ROOT / "examples" / "decoder" / "residual" / "program.json").read_text())
        analysis = analyze_banks(prog)
        stats = {
            "slots": ir_stats(prog)["slot_count"],
            "blocks": 1,
            "static_params": ["grammar"],
            "dynamic_params": ["chunks"],
            "specialized": ["decoder.step"],
            "widened": [],
        }

        # Build against the real repo manifest using relative paths + repo base_dir
        manifest_rel = Path("examples/decoder/manifest.json")
        sources_rel = [Path("examples/decoder/spec.shen"), Path("examples/decoder/grammar.json")]
        orig_cwd = os.getcwd()
        try:
            os.chdir(ROOT)
            report = build_report(
                manifest_rel,
                sources_rel,
                prog,
                stats,
                compiler_version="scd-0.1.0",
                schema_version="2",
                capabilities=["output"],
                bank_analysis=analysis,
                wasm_path=None,
            )
        finally:
            os.chdir(orig_cwd)

        self.assertEqual(report["format"], REPORT_FORMAT)
        self.assertEqual(report["compiler_version"], "scd-0.1.0")
        self.assertEqual(report["schema_version"], "2")
        self.assertEqual(report["capabilities"], ["output"])
        self.assertEqual(report["ir"]["banks"], {"0": {"mode": "hwm", "bound": None}})
        self.assertGreater(report["ir"]["node_count"], 50)
        self.assertEqual(report["ir"]["slot_count"], 11)
        self.assertEqual(report["ir"]["block_count"], 1)
        self.assertTrue(verify_receipt(report, ROOT))

    def test_report_roundtrip_and_tamper_teeth(self):
        """Copy a real manifest + sources + synthetic wasm into a temp dir and test tamper teeth."""
        prog = json.loads((ROOT / "examples" / "decoder" / "residual" / "program.json").read_text())
        analysis = analyze_banks(prog)
        src_dir = ROOT / "tool" / "examples" / "accepted_job"

        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            manifest = work / "node.json"
            spec = work / "spec.shen"
            invariants = work / "invariants.shen"
            wasm = work / "accepted_job.wasm"

            shutil.copy2(src_dir / "node.json", manifest)
            shutil.copy2(src_dir / "spec.shen", spec)
            shutil.copy2(src_dir / "invariants.shen", invariants)
            wasm.write_bytes(b"\x00asm\x01\x00\x00\x00fake-wasm-payload")

            report = build_report(
                manifest,
                [spec, invariants],
                prog,
                {
                    "slots": 11,
                    "blocks": 4,
                    "static_params": ["symbols"],
                    "dynamic_params": ["state", "event"],
                    "specialized": ["job.step"],
                    "widened": [{"fn": "loop", "reason": "widen=2"}],
                },
                compiler_version="scd-0.1.0",
                schema_version="2",
                capabilities=["disk", "output"],
                bank_analysis=analysis,
                wasm_path=wasm,
                base_dir=work,
            )

            report_path = write_report(report, work / "accepted_job.report.json")
            reloaded = load_report(report_path)
            self.assertEqual(reloaded["artifacts"]["wasm_bytes"], wasm.stat().st_size)
            self.assertTrue(verify_receipt(reloaded, work))

            # TEETH 1: Tamper with 1 byte of a source file -> MUST fail
            orig_spec = spec.read_bytes()
            tampered_spec = bytearray(orig_spec)
            tampered_spec[-1] ^= 0x01
            spec.write_bytes(bytes(tampered_spec))
            with self.assertRaises(ReceiptVerificationError):
                verify_receipt(reloaded, work)
            spec.write_bytes(orig_spec)
            self.assertTrue(verify_receipt(reloaded, work))

            # TEETH 2: Tamper with 1 byte of manifest -> MUST fail
            orig_manifest = manifest.read_bytes()
            tampered_manifest = bytearray(orig_manifest)
            tampered_manifest[0] ^= 0x01
            manifest.write_bytes(bytes(tampered_manifest))
            with self.assertRaises(ReceiptVerificationError):
                verify_receipt(reloaded, work)
            manifest.write_bytes(orig_manifest)
            self.assertTrue(verify_receipt(reloaded, work))

            # TEETH 3: Tamper with 1 byte of WASM artifact -> MUST fail
            orig_wasm = wasm.read_bytes()
            tampered_wasm = bytearray(orig_wasm)
            tampered_wasm[-1] ^= 0x01
            wasm.write_bytes(bytes(tampered_wasm))
            with self.assertRaises(ReceiptVerificationError):
                verify_receipt(reloaded, work)
            wasm.write_bytes(orig_wasm)
            self.assertTrue(verify_receipt(reloaded, work))

            # TEETH 4: Tamper with report metadata (compiler_version) -> MUST fail
            tampered_report = json.loads(json.dumps(reloaded))
            tampered_report["compiler_version"] = "scd-9.9.9-tampered"
            with self.assertRaises(ReceiptVerificationError):
                verify_receipt(tampered_report, work)


if __name__ == "__main__":
    unittest.main(verbosity=2)
