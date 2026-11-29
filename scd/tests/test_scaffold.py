"""Phase 0 scaffold verification: re-export parity, CLI dispatch, and negative controls."""
from __future__ import annotations

import importlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent.parent

FACADES = [
    ("scd.core.pe", "tool.pe"),
    ("scd.core.shen_ref", "tool.shen"),
    ("scd.targets.c11", "tool.compile"),
    ("scd.targets.wasm", "tool.wasm"),
    ("scd.targets.maude", "tool.maude"),
    ("scd.verify.sim", "tool.sim"),
    ("scd.verify.hegel", "tool.sim.hegel"),
    ("scd.verify.check", "tool.check"),
    ("scd.verify.conform", "tool.host.conform"),
    ("scd.host.wal", "tool.host.wal"),
    ("scd.host.pack", "tool.host.pack"),
]


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "scd", *args],
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=300,
    )


def test_reexport_parity() -> None:
    for scd_name, tool_name in FACADES:
        scd_mod = importlib.import_module(scd_name)
        tool_mod = importlib.import_module(tool_name)
        expected = [name for name in dir(tool_mod) if not name.startswith("__")]
        assert expected, f"{tool_name} has no public symbols"
        for name in expected:
            assert hasattr(scd_mod, name), f"{scd_name} missing {name} from {tool_name}"
            assert getattr(scd_mod, name) is getattr(tool_mod, name), (
                f"{scd_name}.{name} is not identical to {tool_name}.{name}"
            )
    print(f"reexport_parity: {len(FACADES)} facades verified")


def test_cli_check_kernel() -> None:
    res = run_cli("check", "kernel")
    assert res.returncode == 0, f"check kernel failed:\n{res.stdout}\n{res.stderr}"
    print("cli_check_kernel: ok")


def test_cli_build_native_and_wasm() -> None:
    with tempfile.TemporaryDirectory(prefix="scd-test-build-") as tmp:
        native_dir = Path(tmp) / "native"
        res_native = run_cli("build", "accepted_job", "--target", "native", "-o", str(native_dir))
        assert res_native.returncode == 0, (
            f"build native failed:\n{res_native.stdout}\n{res_native.stderr}"
        )
        lib_ext = "dylib" if sys.platform == "darwin" else "so"
        assert (native_dir / f"node.{lib_ext}").is_file(), "missing native shared library"
        assert (native_dir / "node").is_file(), "missing native executable"
        assert (native_dir / "node.c").is_file(), "missing generated C"
        assert (native_dir / "node.ir.json").is_file(), "missing IR JSON"
        assert '"ir_nodes"' in res_native.stdout, f"missing stats in stdout: {res_native.stdout}"

        wasm_dir = Path(tmp) / "wasm"
        res_wasm = run_cli("build", "accepted_job", "--target", "wasm", "-o", str(wasm_dir))
        assert res_wasm.returncode == 0, (
            f"build wasm failed:\n{res_wasm.stdout}\n{res_wasm.stderr}"
        )
        wasm_file = wasm_dir / "node.wasm"
        assert wasm_file.is_file() and wasm_file.stat().st_size > 0, "missing node.wasm"
        assert '"wasm_bytes"' in res_wasm.stdout, f"missing wasm_bytes in stdout: {res_wasm.stdout}"
    print("cli_build_native_and_wasm: ok")


def test_cli_replay_positive_and_negative() -> None:
    from scd.targets import c11
    from scd.verify import sim
    from tool.schema import Schema

    manifest = ROOT / "tool" / "examples" / "accepted_job" / "node.json"
    schema = Schema(manifest)

    with tempfile.TemporaryDirectory(prefix="scd-test-replay-") as tmp:
        native = c11.build(schema, Path(tmp) / "build", executable=False)
        prof = sim.profile(nodes=1, timed=True)
        # Generate a minimal valid scripted trace (boot + two loaded events)
        actions = [
            (["local", 0, ["loaded", 0, 0, 0, 0, 0]], []),
            (["local", 0, ["loaded", 1, 1, 0, 0, 0]], []),
        ]
        trace = sim.script(native, sim.Workload(), prof, actions, seed=None)
        trace_file = Path(tmp) / "valid.trace.json"
        trace_file.write_text(sim.dumps(trace))

        res_ok = run_cli("replay", "accepted_job", str(trace_file))
        assert res_ok.returncode == 0, f"replay valid trace failed:\n{res_ok.stdout}\n{res_ok.stderr}"
        assert "replayed 3 steps" in res_ok.stdout, res_ok.stdout

    # Negative control: mutant trace must diverge when replayed against the good spec
    mutant_trace = ROOT / "tool" / "examples" / "accepted_job" / "mutants" / "reply-before-ack.trace.json"
    res_bad = run_cli("replay", "accepted_job", str(mutant_trace))
    assert res_bad.returncode != 0, "mutant trace unexpectedly replayed cleanly against good spec"
    print("cli_replay_positive_and_negative: ok")


def test_negative_controls() -> None:
    # Unknown command must exit non-zero
    res = run_cli("not_a_real_command")
    assert res.returncode != 0, "unknown command exited 0"

    # No command must exit non-zero
    res = run_cli()
    assert res.returncode != 0, "empty argv exited 0"

    # Unknown check target must exit non-zero
    res = run_cli("check", "nonexistent_target_xyz")
    assert res.returncode != 0, "unknown check target exited 0"

    # Unknown build target must exit non-zero
    with tempfile.TemporaryDirectory(prefix="scd-test-neg-") as tmp:
        res = run_cli("build", "accepted_job", "--target", "bogus", "-o", tmp)
        assert res.returncode != 0, "unknown build target exited 0"

        # Missing manifest must exit non-zero
        res = run_cli("build", "does_not_exist_manifest", "-o", tmp)
        assert res.returncode != 0, "missing manifest exited 0"

    # cogen placeholder reports cleanly when scd.core.cogen is absent
    try:
        importlib.import_module("scd.core.cogen")
    except ModuleNotFoundError:
        res = run_cli("cogen")
        assert res.returncode != 0, "unwired cogen exited 0"
        assert "not yet wired" in res.stderr, f"unexpected cogen stderr: {res.stderr}"

    print("negative_controls: ok")


def main() -> int:
    test_reexport_parity()
    test_cli_check_kernel()
    test_cli_build_native_and_wasm()
    test_cli_replay_positive_and_negative()
    test_negative_controls()
    print("ALL SCAFFOLD TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
