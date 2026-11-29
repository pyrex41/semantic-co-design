"""Tests and negative-control teeth for Phase 4A: Static C Library Target & CLI Wiring.

Run with:
    nix develop -c python3 -m scd.tests.test_static_lib
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from scd.core.report import (
    REPORT_FORMAT,
    ReceiptVerificationError,
    load_report,
    verify_receipt,
)
from scd.targets.static_lib import build_static_lib

ROOT = Path(__file__).resolve().parents[2]
PATTERNS_DIR = ROOT / "experiments" / "patterns"
PATTERNS_PROFILE = PATTERNS_DIR / "profile.json"
PATTERNS_CLIENT = PATTERNS_DIR / "client.c"
VM_INTERP = ROOT / "experiments" / "ordinary_vm" / "interpreter.shen"
CLANG = os.environ.get("CLANG", "clang")


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "scd", *args],
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=300,
    )


def _link_and_run_client(lib_dir: Path, work_dir: Path, bin_name: str = "client") -> str:
    binary = work_dir / bin_name
    subprocess.run(
        [
            CLANG,
            "-std=c11",
            "-O2",
            "-I",
            str(lib_dir),
            str(PATTERNS_CLIENT),
            str(lib_dir / "libpatterns.a"),
            "-o",
            str(binary),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    proc = subprocess.run(
        [str(binary)],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return proc.stdout.strip()


def _flip_one_byte(path: Path) -> None:
    data = bytearray(path.read_bytes())
    assert len(data) > 0, f"cannot tamper empty file: {path}"
    data[-1] ^= 0x01
    path.write_bytes(bytes(data))


def test_static_lib_api_and_cli_build_and_link() -> None:
    with tempfile.TemporaryDirectory(prefix="scd-static-lib-") as tmp:
        tmp_path = Path(tmp)

        # 1a. Build via Python API
        api_out = tmp_path / "api_out"
        artifact = build_static_lib(PATTERNS_PROFILE, api_out)
        assert (api_out / "patterns.h").is_file()
        assert (api_out / "patterns.c").is_file()
        assert (api_out / "libpatterns.a").is_file()
        assert (api_out / "patterns.report.json").is_file()
        assert (api_out / "report.json").is_file()
        assert artifact.archive == (api_out / "libpatterns.a").resolve()

        stdout_api = _link_and_run_client(api_out, tmp_path, "client_api")
        assert stdout_api == "queue=2 total=34 transfer=42", f"unexpected stdout: {stdout_api!r}"

        # 1b. Build via `python3 -m scd build ... --target static-lib`
        cli_out = tmp_path / "cli_out"
        res = run_cli(
            "build",
            str(PATTERNS_PROFILE),
            "--target",
            "static-lib",
            "-o",
            str(cli_out),
        )
        assert res.returncode == 0, f"scd build --target static-lib failed:\n{res.stdout}\n{res.stderr}"
        assert (cli_out / "patterns.h").is_file()
        assert (cli_out / "patterns.c").is_file()
        assert (cli_out / "libpatterns.a").is_file()
        assert (cli_out / "patterns.report.json").is_file()
        assert (cli_out / "report.json").is_file()

        stdout_cli = _link_and_run_client(cli_out, tmp_path, "client_cli")
        assert stdout_cli == "queue=2 total=34 transfer=42", f"unexpected CLI stdout: {stdout_cli!r}"

    print("PASS: static_lib API & CLI build + client.c link -> queue=2 total=34 transfer=42")


def test_receipt_verification_and_tamper_teeth() -> None:
    with tempfile.TemporaryDirectory(prefix="scd-receipt-teeth-") as tmp:
        tmp_path = Path(tmp)
        profile_copy = tmp_path / "profile.json"
        shutil.copy2(PATTERNS_PROFILE, profile_copy)

        out_dir = tmp_path / "out"
        res = run_cli("build", str(profile_copy), "--target", "static-lib", "-o", str(out_dir))
        assert res.returncode == 0, f"build failed:\n{res.stdout}\n{res.stderr}"

        report = load_report(out_dir / "report.json")
        named_report = load_report(out_dir / "patterns.report.json")
        assert report == named_report, "report.json and patterns.report.json diverged"
        assert report["format"] == REPORT_FORMAT
        assert verify_receipt(report, out_dir) is True

        # Tooth 2a: Tampering 1 byte of the generated archive MUST fail verify_receipt
        archive_path = out_dir / "libpatterns.a"
        orig_archive = archive_path.read_bytes()
        _flip_one_byte(archive_path)
        try:
            verify_receipt(report, out_dir)
            raise AssertionError("TOOTH FAILED: 1-byte archive tamper passed verify_receipt")
        except ReceiptVerificationError:
            pass
        finally:
            archive_path.write_bytes(orig_archive)

        assert verify_receipt(report, out_dir) is True

        # Tooth 2b: Tampering 1 byte of the profile JSON MUST fail verify_receipt
        orig_profile = profile_copy.read_bytes()
        _flip_one_byte(profile_copy)
        try:
            verify_receipt(report, out_dir)
            raise AssertionError("TOOTH FAILED: 1-byte profile tamper passed verify_receipt")
        except ReceiptVerificationError:
            pass
        finally:
            profile_copy.write_bytes(orig_profile)

        assert verify_receipt(report, out_dir) is True

    print("PASS: report.json verify_receipt + 1-byte archive & profile tamper teeth")


def test_semantic_change_tooth_reversed_handlers() -> None:
    with tempfile.TemporaryDirectory(prefix="scd-semantic-tooth-") as tmp:
        tmp_path = Path(tmp)
        profile = json.loads(PATTERNS_PROFILE.read_text(encoding="utf-8"))
        # Reverse handlers: [[10, 1], [100, 2]] -> input 125 >= 10 matches first => queue=1
        profile["review_queue"]["handlers"] = list(reversed(profile["review_queue"]["handlers"]))
        temp_profile = tmp_path / "reversed_profile.json"
        temp_profile.write_text(json.dumps(profile, indent=2) + "\n", encoding="utf-8")

        out_dir = tmp_path / "out"
        res = run_cli("build", str(temp_profile), "--target", "static-lib", "-o", str(out_dir))
        assert res.returncode == 0, f"reversed build failed:\n{res.stdout}\n{res.stderr}"

        stdout = _link_and_run_client(out_dir, tmp_path, "client_reversed")
        assert stdout == "queue=1 total=34 transfer=42", (
            f"TOOTH FAILED: expected queue=1 after reversing handlers, got {stdout!r}"
        )

    print("PASS: semantic change tooth (reversed handlers -> queue=1 total=34 transfer=42)")


def test_generic_ir_entry_with_scratch_bank() -> None:
    """Verify static_lib supports generic IR entries including live scratch-bounds inference."""
    with tempfile.TemporaryDirectory(prefix="scd-generic-ir-") as tmp:
        tmp_path = Path(tmp)
        # Program: write input[0] into bank 0 at index 3, read it back, add 7, emit.
        profile = {
            "bank_echo": {
                "ir": [
                    "seq",
                    ["put", 0, 3, ["at", 0]],
                    ["emit", ["add", ["get", 0, 3], 7]],
                ]
            }
        }
        out_dir = tmp_path / "out"
        artifact = build_static_lib(profile, out_dir, name="custom")
        assert artifact.bank_analysis[0] == {"mode": "static", "bound": 4}
        c_code = (out_dir / "custom.c").read_text(encoding="utf-8")
        assert "memset(bank_0, 0, (size_t)4 * sizeof(int64_t));" in c_code
        assert "sizeof bank_0" not in c_code
        assert verify_receipt(load_report(out_dir / "custom.report.json"), out_dir) is True

        driver_c = tmp_path / "driver.c"
        driver_c.write_text(
            '#include "custom.h"\n'
            "#include <inttypes.h>\n"
            "#include <stdio.h>\n"
            "int main(void) {\n"
            "    uint32_t x[] = {35};\n"
            '    printf("%" PRId64 "\\n", pat_bank_echo(x, 1));\n'
            "    return 0;\n"
            "}\n",
            encoding="utf-8",
        )
        driver_bin = tmp_path / "driver"
        subprocess.run(
            [CLANG, "-std=c11", "-O2", "-I", str(out_dir), str(driver_c), str(out_dir / "libcustom.a"), "-o", str(driver_bin)],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        proc = subprocess.run([str(driver_bin)], check=True, capture_output=True, text=True, timeout=30)
        assert proc.stdout.strip() == "42", f"unexpected generic IR output: {proc.stdout!r}"

    print("PASS: generic IR entry with static scratch-bank bound + C11 execution")


def test_cli_cogen_end_to_end() -> None:
    with tempfile.TemporaryDirectory(prefix="scd-cli-cogen-") as tmp:
        tmp_path = Path(tmp)
        sum_bin = tmp_path / "sum"
        py_out = tmp_path / "vm_compiler.py"
        shen_out = tmp_path / "vm_staged.shen"

        res = run_cli(
            "cogen",
            str(VM_INTERP),
            "vm.fold",
            "S,S,D",
            "--emit-py",
            str(py_out),
            "--emit-shen",
            str(shen_out),
            "--compile-static",
            "[[[0],[2]],0]",
            "-o",
            str(sum_bin),
        )
        assert res.returncode == 0, f"scd cogen failed:\n{res.stdout}\n{res.stderr}"
        assert sum_bin.is_file(), "missing compiled sum binary"
        assert py_out.is_file() and "def compile_program" in py_out.read_text(encoding="utf-8")
        assert shen_out.is_file() and "staged." in shen_out.read_text(encoding="utf-8")

        proc = subprocess.run(
            [str(sum_bin)],
            input="5 8 13\n",
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.stdout.strip() == "26", f"expected '26', got {proc.stdout!r}"

        # Negative control: invalid division must fail cleanly with non-zero exit
        bad = run_cli("cogen", str(VM_INTERP), "vm.fold", "S,BOGUS,D")
        assert bad.returncode != 0, "invalid division unexpectedly exited 0"

    print("PASS: scd cogen vm.fold S,S,D --compile-static -> sum(5 8 13) == 26")


def test_cli_build_emits_verified_report_for_native_and_wasm() -> None:
    with tempfile.TemporaryDirectory(prefix="scd-build-report-") as tmp:
        tmp_path = Path(tmp)

        native_dir = tmp_path / "native"
        res_native = run_cli("build", "accepted_job", "--target", "native", "-o", str(native_dir))
        assert res_native.returncode == 0, f"native build failed:\n{res_native.stdout}\n{res_native.stderr}"
        native_report = load_report(native_dir / "report.json")
        assert native_report["format"] == REPORT_FORMAT
        assert verify_receipt(native_report, native_dir) is True

        wasm_dir = tmp_path / "wasm"
        res_wasm = run_cli("build", "accepted_job", "--target", "wasm", "-o", str(wasm_dir))
        assert res_wasm.returncode == 0, f"wasm build failed:\n{res_wasm.stdout}\n{res_wasm.stderr}"
        wasm_report = load_report(wasm_dir / "report.json")
        assert wasm_report["format"] == REPORT_FORMAT
        assert wasm_report["receipt"]["wasm"] is not None
        assert verify_receipt(wasm_report, wasm_dir) is True

        # Tooth: 1-byte tamper of node.wasm MUST fail verify_receipt
        wasm_file = wasm_dir / "node.wasm"
        orig_wasm = wasm_file.read_bytes()
        _flip_one_byte(wasm_file)
        try:
            verify_receipt(wasm_report, wasm_dir)
            raise AssertionError("TOOTH FAILED: 1-byte node.wasm tamper passed verify_receipt")
        except ReceiptVerificationError:
            pass
        finally:
            wasm_file.write_bytes(orig_wasm)

    print("PASS: native & wasm scd build emit verified report.json (+ wasm tamper tooth)")


def main() -> int:
    test_static_lib_api_and_cli_build_and_link()
    test_receipt_verification_and_tamper_teeth()
    test_semantic_change_tooth_reversed_handlers()
    test_generic_ir_entry_with_scratch_bank()
    test_cli_cogen_end_to_end()
    test_cli_build_emits_verified_report_for_native_and_wasm()
    print("ALL STATIC-LIB & CLI TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
