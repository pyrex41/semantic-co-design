"""Unified CLI for Semantic Co-Design (`scd`).

Usage:
  python3 -m scd check <target...>
  python3 -m scd build <name-or-manifest> [--target native|wasm|static-lib] [-o <dir>]
  python3 -m scd run <host.json | packed-dir ...>
  python3 -m scd judge [args...]
  python3 -m scd replay <manifest> <trace.json> [--target native|wasm]
  python3 -m scd cogen <interp.shen> <entry> <division> [--emit-py FILE] [--emit-shen FILE] [--compile-static JSON -o BIN]
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import importlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile

from scd import __version__ as SCD_VERSION

ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent / "tests"


def resolve_manifest(spec: str) -> Path:
    """Resolve a manifest path or short example/target name to its node.json."""
    path = Path(spec)
    candidates = [
        path,
        path / "node.json",
        ROOT / "tool" / "examples" / spec / "node.json",
        ROOT / "targets" / spec / "node.json",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(f"manifest not found for {spec!r}")


@contextmanager
def node_target_env(target: str):
    """Temporarily set or clear NODE_TARGET for tool.compile.build."""
    previous = os.environ.get("NODE_TARGET")
    try:
        if target == "wasm":
            os.environ["NODE_TARGET"] = "wasm"
        else:
            os.environ.pop("NODE_TARGET", None)
        yield
    finally:
        if previous is None:
            os.environ.pop("NODE_TARGET", None)
        else:
            os.environ["NODE_TARGET"] = previous


def discover_scd_tests() -> list[str]:
    """Return sorted module names for scd/tests/test_*.py."""
    if not TESTS_DIR.is_dir():
        return []
    return sorted(
        p.stem for p in TESTS_DIR.glob("test_*.py")
        if p.is_file()
    )


def _run_scd_test_module(stem: str) -> int:
    mod = importlib.import_module(f"scd.tests.{stem}")
    runner = getattr(mod, "main", None)
    if callable(runner):
        result = runner()
        return 0 if result is None else int(result)
    return 0


def cmd_check(argv: list[str]) -> int:
    if not argv:
        print("usage: python3 -m scd check <target...>", file=sys.stderr)
        return 2
    from tool.__main__ import main as tool_main

    available_tests = set(discover_scd_tests())
    for name in argv:
        if name in ("tests", "scd"):
            for stem in discover_scd_tests():
                rc = _run_scd_test_module(stem)
                if rc != 0:
                    return rc
            continue
        if name in available_tests:
            rc = _run_scd_test_module(name)
            if rc != 0:
                return rc
            continue
        if f"test_{name}" in available_tests:
            rc = _run_scd_test_module(f"test_{name}")
            if rc != 0:
                return rc
            continue
        try:
            rc = tool_main(["check", name])
        except ModuleNotFoundError as exc:
            if exc.name in (f"targets.{name}", f"targets.{name}.check"):
                print(f"scd check: unknown target {name!r}", file=sys.stderr)
                return 2
            raise
        if rc != 0:
            return rc
    return 0


def resolve_profile(spec: str) -> Path:
    """Resolve a static-lib JSON profile path or short experiment name."""
    path = Path(spec)
    candidates = [
        path,
        ROOT / spec,
        ROOT / "experiments" / spec / "profile.json",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(f"profile not found for {spec!r}")


def cmd_build(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="scd build")
    parser.add_argument("manifest", help="manifest/profile path or example/target name")
    parser.add_argument(
        "--target",
        choices=("native", "wasm", "static-lib"),
        default="native",
    )
    parser.add_argument(
        "--name",
        default=None,
        help="library name for --target static-lib (default: patterns)",
    )
    parser.add_argument(
        "-o", "--output", dest="output", default=None,
        help="output directory for compiled artifacts",
    )
    args = parser.parse_args(argv)

    if args.target == "static-lib":
        try:
            profile_path = resolve_profile(args.manifest)
        except FileNotFoundError as exc:
            print(f"scd build: {exc}", file=sys.stderr)
            return 2

        lib_name = args.name or "patterns"
        out_dir = Path(args.output) if args.output else Path("build") / lib_name
        from scd.targets.static_lib import build_static_lib

        artifact = build_static_lib(profile_path, out_dir, name=lib_name)
        print(artifact.archive, artifact.header, json.dumps(artifact.stats, sort_keys=True))
        return 0

    try:
        manifest = resolve_manifest(args.manifest)
    except FileNotFoundError as exc:
        print(f"scd build: {exc}", file=sys.stderr)
        return 2

    out_dir = Path(args.output) if args.output else Path("build") / manifest.parent.name

    from scd.core.ir import analyze_banks
    from scd.core.report import build_report, verify_receipt, write_report
    from tool.compile import DEPTH as COMPILE_DEPTH, build
    from tool.schema import Schema

    schema = Schema(manifest)
    with node_target_env(args.target):
        artifact = build(schema, out_dir)

    ir_path = out_dir / "node.ir.json"
    ir_tree = json.loads(ir_path.read_text(encoding="utf-8"))
    slot_bound = max(int(artifact.stats.get("slots", 1)), 1)
    bank_analysis = analyze_banks(ir_tree, slots=slot_bound, depth=COMPILE_DEPTH)
    spec_path = schema.directory / schema.manifest["spec"]
    wasm_path = (out_dir / "node.wasm") if args.target == "wasm" else None
    capabilities = sorted(
        {kind.role for kind in (*schema.events.values(), *schema.effects.values()) if kind.role}
    )
    report = build_report(
        manifest,
        [spec_path],
        ir_tree,
        artifact.stats,
        compiler_version=f"scd/{SCD_VERSION}",
        schema_version=str(schema.manifest.get("schema_version", "node-manifest/1")),
        capabilities=capabilities,
        bank_analysis=bank_analysis,
        wasm_path=wasm_path,
        base_dir=out_dir.resolve(),
    )
    verify_receipt(report, out_dir.resolve())
    write_report(report, out_dir / "report.json")

    print(artifact.library, artifact.executable, json.dumps(artifact.stats, sort_keys=True))
    return 0


def cmd_run(argv: list[str]) -> int:
    if not argv:
        print("usage: python3 -m scd run <host.json | packed-dir ...>", file=sys.stderr)
        return 2
    from tool.host.__main__ import Host, configuration

    Host(configuration(argv)).run()
    return 0


def cmd_judge(argv: list[str]) -> int:
    saved_argv = sys.argv
    try:
        sys.argv = ["scd judge", *argv]
        runpy.run_module("tool.host.conform", run_name="__main__")
        return 0
    except SystemExit as exc:
        if exc.code is None:
            return 0
        if isinstance(exc.code, int):
            return exc.code
        print(exc.code, file=sys.stderr)
        return 1
    finally:
        sys.argv = saved_argv


class _TraceWorkload:
    """Generic sim.Workload that replays recorded client steps from a sim-trace/2 trace."""

    def __init__(self, steps: list[dict]):
        self._steps = [s for s in steps if s.get("kind") == "client"]

    def initial(self, profile):
        return 0

    def actions(self, world):
        from tool.sim import freeze
        if world.client < len(self._steps):
            return [freeze(self._steps[world.client]["action"][1:])]
        return []

    def apply(self, world, action, draw):
        from tool.sim import freeze
        step = self._steps[world.client]
        world.client += 1
        event = freeze(step["event"])
        node = step["node"]
        world.request(node, event, draw)
        return {"node": node, "event": event}

    def deliver(self, world, payload, draw):
        return {}

    def observe(self, world):
        return ("client", world.client)


def cmd_replay(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="scd replay")
    parser.add_argument("manifest", help="manifest path or example/target name")
    parser.add_argument("trace", help="path to a sim-trace/2 JSON file")
    parser.add_argument("--target", choices=("native", "wasm"), default="native")
    args = parser.parse_args(argv)

    try:
        manifest = resolve_manifest(args.manifest)
    except FileNotFoundError as exc:
        print(f"scd replay: {exc}", file=sys.stderr)
        return 2

    trace_path = Path(args.trace)
    if not trace_path.is_file():
        print(f"scd replay: trace file not found: {trace_path}", file=sys.stderr)
        return 2

    trace = json.loads(trace_path.read_text())

    from tool import sim
    from tool.compile import build
    from tool.schema import Schema

    schema = Schema(manifest)
    with tempfile.TemporaryDirectory(prefix="scd-replay-") as tmp:
        with node_target_env(args.target):
            artifact = build(schema, tmp, executable=False)
        workload = _TraceWorkload(trace.get("steps", []))
        try:
            again = sim.replay(artifact, workload, trace)
        except (sim.Divergence, sim.SimError) as exc:
            print(f"scd replay: {exc}", file=sys.stderr)
            return 1

    print(f"replayed {len(again['steps'])} steps ({again['end']}) digest={sim.digest(again)}")
    return 0


def _parse_division(spec: str) -> list[str]:
    valid = {"S", "PS", "D", "D_LIST"}
    parts = [tok.strip() for tok in spec.split(",") if tok.strip()]
    if not parts:
        raise ValueError("division must contain at least one binding time (S, PS, D, D_LIST)")
    for tok in parts:
        if tok not in valid:
            raise ValueError(f"invalid binding time {tok!r}; expected one of {sorted(valid)}")
    return parts


def cmd_cogen(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="scd cogen")
    parser.add_argument("interp", help="path to first-order Shen interpreter (.shen)")
    parser.add_argument("entry", help="entry function name (e.g. vm.fold)")
    parser.add_argument("division", help="comma-separated binding-time division (e.g. S,S,D)")
    parser.add_argument("--emit-py", dest="emit_py", default=None,
                        help="write generated standalone Python compiler to FILE")
    parser.add_argument("--emit-shen", dest="emit_shen", default=None,
                        help="write generated staged Shen module to FILE")
    parser.add_argument("--compile-static", dest="compile_static", default=None,
                        help="JSON static argument(s) to specialize via the generated compiler")
    parser.add_argument("-o", "--output", dest="output", default=None,
                        help="output native binary path for --compile-static")
    args = parser.parse_args(argv)

    interp_path = Path(args.interp)
    if not interp_path.is_file():
        print(f"scd cogen: interpreter file not found: {interp_path}", file=sys.stderr)
        return 2

    from scd.core.bta import BTAError
    from scd.core.cogen import cogen
    from scd.core.ir import generate as ir_generate

    try:
        division = _parse_division(args.division)
        compiler = cogen(interp_path, args.entry, division)
    except (BTAError, ValueError) as exc:
        print(f"scd cogen: {exc}", file=sys.stderr)
        return 2

    if args.emit_py:
        out_py = Path(args.emit_py)
        out_py.parent.mkdir(parents=True, exist_ok=True)
        out_py.write_text(compiler.python_source, encoding="utf-8")

    if args.emit_shen:
        out_shen = Path(args.emit_shen)
        out_shen.parent.mkdir(parents=True, exist_ok=True)
        out_shen.write_text(compiler.shen_source, encoding="utf-8")

    if args.compile_static is not None:
        try:
            static_val = json.loads(args.compile_static)
            ir_tree = (
                compiler.compile()
                if compiler.num_static_args == 0
                else compiler.compile(static_val)
            )
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            print(f"scd cogen: {exc}", file=sys.stderr)
            return 2

        if args.output:
            out_bin = Path(args.output)
            out_bin.parent.mkdir(parents=True, exist_ok=True)
            c_src = ir_generate(ir_tree)
            clang = os.environ.get("CLANG", "clang")
            with tempfile.TemporaryDirectory(dir=out_bin.parent) as tmp:
                tmp_bin = Path(tmp) / out_bin.name
                subprocess.run(
                    [clang, "-std=c11", "-O2", "-x", "c", "-", "-o", str(tmp_bin)],
                    input=c_src,
                    text=True,
                    check=True,
                    timeout=60,
                )
                os.replace(tmp_bin, out_bin)
            print(out_bin)
        else:
            print(json.dumps(ir_tree))
    elif not args.emit_py and not args.emit_shen:
        print(
            json.dumps(
                {
                    "entry": args.entry,
                    "division": division,
                    "num_static_args": compiler.num_static_args,
                },
                sort_keys=True,
            )
        )

    return 0


COMMANDS = {
    "check": cmd_check,
    "build": cmd_build,
    "run": cmd_run,
    "judge": cmd_judge,
    "replay": cmd_replay,
    "cogen": cmd_cogen,
}


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0 if argv else 2
    cmd, rest = argv[0], argv[1:]
    handler = COMMANDS.get(cmd)
    if handler is None:
        print(f"scd: unknown command {cmd!r}\n\n{__doc__.strip()}", file=sys.stderr)
        return 2
    try:
        return int(handler(rest))
    except SystemExit as exc:
        if exc.code is None:
            return 0
        return exc.code if isinstance(exc.code, int) else 1


if __name__ == "__main__":
    sys.exit(main())
