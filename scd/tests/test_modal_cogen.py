"""Tests and negative-control teeth for Phase 1.5: Modal Staging, BTA & Direct cogen.

Run with:
    nix develop -c python3 -m scd.tests.test_modal_cogen
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import random
import re
import subprocess
from tempfile import TemporaryDirectory

from experiments.ordinary_vm.derive import INPUT, derive, static
from specializer.backend import expression as validate_expr, generate, normalize
from specializer.replay import native
from tool.shen import evaluate as shen_eval, term as shen_term

from scd.core.bta import AnnLift, BTAError, D, D_LIST, PS, S, analyze
from scd.core.cogen import cogen

ROOT = Path(__file__).resolve().parents[2]
STAGE_SHEN = ROOT / "scd/core/stage.shen"
VM_INTERP = ROOT / "experiments/ordinary_vm/interpreter.shen"
SHEN_JIT = os.environ.get("SHEN_JIT", "shen-jit")
CLANG = os.environ.get("CLANG", "clang")


def _strip_lit(tree):
    """Convert `[lit N]` from stage.shen into raw integer literals for backend.py."""
    if isinstance(tree, (list, tuple)):
        if len(tree) == 2 and tree[0] == "lit":
            return tree[1]
        return [_strip_lit(x) for x in tree]
    return tree


def _count_op(tree, op: str) -> int:
    if not isinstance(tree, list):
        return 0
    return (1 if tree and tree[0] == op else 0) + sum(_count_op(x, op) for x in tree[1:])


def _compile_and_run_c(work: Path, name: str, ir_tree, rows: list[list[int]]) -> list[list[int]]:
    binary = work / name
    c_src = generate(ir_tree)
    subprocess.run(
        [CLANG, "-std=c11", "-O2", "-x", "c", "-", "-o", str(binary)],
        input=c_src,
        text=True,
        check=True,
        timeout=30,
    )
    return native(binary, rows)


def _shen_vm_results(interp_path: Path, program, seed: int, rows: list[list[int]]) -> list[int]:
    exprs = [
        f"(vm.fold {shen_term(program)} {seed} {shen_term(row)})"
        for row in rows
    ]
    return [int(v) for v in shen_eval([interp_path], exprs)]


# ---------------------------------------------------------------------------
# 1. Modal Sequent Staging (`stage.shen`) under `shen-jit (tc +)`
# ---------------------------------------------------------------------------

def test_stage_shen_typechecks_and_evaluates():
    proc = subprocess.run(
        [
            SHEN_JIT, "eval",
            "-e", "(tc +)",
            "-l", str(STAGE_SHEN),
            "-e", "(staged-pow 3 (c-var 0))",
            "-e", "(staged-square (c-at (c-lit 0)))",
            "-e", "(staged-vm-exec [[1 31] [3] [0] [2]] [(c-var 0)] (c-at (c-var 1)))",
            "-e", "(c-if (c-lt (c-var 0) (c-len)) (c-sub (c-var 0) (c-lit 1)) (c-lit 0))",
            "-e", "(c-eq (c-var 0) (c-lit 42))",
        ],
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"stage.shen failed under (tc +):\n{proc.stdout}\n{proc.stderr}"
    assert "typechecked in" in proc.stdout, f"expected sequent typecheck summary:\n{proc.stdout}"
    assert "[mul [var 0] [mul [var 0] [var 0]]]" in proc.stdout
    assert "[let 0 [at [lit 0]] [mul [var 0] [var 0]]]" in proc.stdout
    assert "[u32 [add [u32 [mul [var 0] [lit 31]]] [at [var 1]]]]" in proc.stdout
    assert "[if [lt [var 0] [len]] [sub [var 0] [lit 1]] [lit 0]]" in proc.stdout
    assert "[eq [var 0] [lit 42]]" in proc.stdout

    # Verify stage.shen expression IR lowers cleanly to specializer/backend.py IR
    vals = shen_eval(
        [STAGE_SHEN],
        [
            "(staged-pow 3 (c-var 0))",
            "(staged-vm-exec [[1 31] [3] [0] [2]] [(c-var 0)] (c-at (c-var 1)))",
        ],
    )
    for val in vals:
        ir = _strip_lit(val)
        validate_expr(ir, 0)
    print("PASS: stage.shen typechecks under (tc +) and evaluates to valid IR")


# ---------------------------------------------------------------------------
# 2. Teeth: Stage-Error Mutants MUST be rejected by `shen-jit (tc +)`
# ---------------------------------------------------------------------------

def test_stage_error_teeth_rejected():
    mutants = {
        "code-boolean-in-static-if": """
(define bad-if
  { (code boolean) --> number }
  C -> (if C 1 2))
""",
        "code-number-in-static-add": """
(define bad-add
  { (code number) --> number }
  X -> (+ X 1))
""",
        "unlifted-number-in-c-add": """
(define bad-unlift
  { number --> (code number) }
  N -> (c-add N (c-lit 1)))
""",
    }
    with TemporaryDirectory() as tmp:
        for name, code in mutants.items():
            path = Path(tmp) / f"{name}.shen"
            path.write_text(code)
            proc = subprocess.run(
                [SHEN_JIT, "eval", "-e", "(tc +)", "-l", str(STAGE_SHEN), "-l", str(path)],
                text=True,
                capture_output=True,
                timeout=30,
            )
            combined = proc.stdout + proc.stderr
            assert proc.returncode != 0 and "type error" in combined.lower(), (
                f"TOOTH FAILED: mutant '{name}' was NOT rejected by shen-jit (tc +)!\n{combined}"
            )
    print(f"PASS: all {len(mutants)} stage-error teeth rejected by shen-jit (tc +)")


# ---------------------------------------------------------------------------
# 3. Offline BTA Fixed Point, Lift Insertion & Error Teeth
# ---------------------------------------------------------------------------

def test_bta_analysis_and_teeth():
    ann = analyze(VM_INTERP, "vm.fold", ["S", "S", "D"])
    assert ann.functions["vm.fold"].param_bts == (S, D, D_LIST)
    assert ann.functions["vm.fold"].return_bt == D
    assert ann.functions["vm.execute"].param_bts == (S, PS, D)
    assert ann.functions["vm.execute"].return_bt == D
    assert ann.functions["vm.word"].param_bts == (D,)
    assert ann.functions["vm.word"].return_bt == D

    # Verify explicit AnnLift markers were inserted where S flows into D
    def has_lift(node) -> bool:
        if isinstance(node, AnnLift):
            return True
        if hasattr(node, "__dataclass_fields__"):
            return any(has_lift(getattr(node, f)) for f in node.__dataclass_fields__)
        if isinstance(node, tuple):
            return any(has_lift(x) for x in node)
        return False

    assert has_lift(ann.functions["vm.word"].clauses[0].body), "expected AnnLift on 4294967296"
    assert has_lift(ann.functions["vm.execute"].clauses[2].body), "expected AnnLift on push-const N"

    # Also verify [Prog: S, Acc: D, Input: D] division
    ann_sdd = analyze(VM_INTERP, "vm.fold", ["S", "D", "D"])
    assert ann_sdd.functions["vm.fold"].param_bts == (S, D, D_LIST)

    # Negative-control BTA teeth: invalid binding-time flows MUST raise BTAError
    bad_cases = [
        (
            "destructure-dynamic-list-in-helper",
            "(define bad [] -> 0 [H | T] -> (+ H (bad T)))",
            "bad",
            ["D"],
        ),
        (
            "dynamic-if-returning-static-list",
            "(define bad X -> (if (< X 10) [X 1] [X 2]))",
            "bad",
            ["D"],
        ),
        (
            "scalar-prim-on-ps-list",
            "(define bad X -> (+ [X] 1))",
            "bad",
            ["D"],
        ),
        (
            "invalid-division-tag",
            "(define ok X -> (+ X 1))",
            "ok",
            ["X"],
        ),
    ]
    for label, src, entry, div in bad_cases:
        try:
            analyze(src, entry, div)
        except BTAError:
            pass
        else:
            raise AssertionError(f"TOOTH FAILED: BTA did not reject '{label}'")
    print("PASS: BTA fixed point, AnnLift insertion, and 4 BTA error teeth verified")


# ---------------------------------------------------------------------------
# 4. Differential Check: 2nd/3rd Futamura Projection via Direct `cogen`
# ---------------------------------------------------------------------------

def test_cogen_vm_differential():
    rng = random.Random(314)
    rows = [[], [5, 8, 13], [2**32 - 1, 1]] + [
        [rng.randrange(2**32) for _ in range(n)] for n in range(1, 16)
    ]

    compiler = cogen(VM_INTERP, "vm.fold", ["S", "S", "D"])
    assert "def fn_vm_execute(" in compiler.python_source
    assert "def compile_program(" in compiler.python_source
    assert "(define staged.vm.execute" in compiler.shen_source

    sum_seed, _, sum_prog = json.loads((ROOT / "examples/vm/sum.json").read_text())
    chk_seed, _, chk_prog = json.loads((ROOT / "examples/vm/checksum.json").read_text())

    # Verify both .compile([prog, seed]) and .compile(prog, seed) conventions
    sum_ir = compiler.compile([sum_prog, sum_seed])
    assert sum_ir == compiler.compile(sum_prog, sum_seed)
    chk_ir = compiler.compile(chk_prog, chk_seed)

    # Verify tagless residual structure: single while loop, no runtime if/dispatch
    assert _count_op(sum_ir, "while") == 1 and _count_op(sum_ir, "if") == 0
    assert _count_op(chk_ir, "while") == 1 and _count_op(chk_ir, "if") == 0

    expected_sum = [sum(row) % 2**32 for row in rows]

    def ref_checksum(row):
        acc = 17
        for x in row:
            acc = (31 * acc + x) % 2**32
        return acc

    expected_chk = [ref_checksum(row) for row in rows]

    with TemporaryDirectory() as tmp:
        work = Path(tmp)

        # Compare cogen native C11 binary vs shen-jit vs experiments/ordinary_vm/derive.py vs Python
        assert _shen_vm_results(VM_INTERP, sum_prog, sum_seed, rows) == expected_sum
        assert _shen_vm_results(VM_INTERP, chk_prog, chk_seed, rows) == expected_chk

        assert _compile_and_run_c(work, "cogen_sum", sum_ir, rows) == [[n] for n in expected_sum]
        assert _compile_and_run_c(work, "cogen_chk", chk_ir, rows) == [[n] for n in expected_chk]

        # Independent oracle: experiments/ordinary_vm/derive.py
        derive_sum_ir = normalize(derive(VM_INTERP, "vm.fold", [static(sum_prog), sum_seed, INPUT]))
        derive_chk_ir = normalize(derive(VM_INTERP, "vm.fold", [static(chk_prog), chk_seed, INPUT]))
        assert _compile_and_run_c(work, "derive_sum", derive_sum_ir, rows) == [[n] for n in expected_sum]
        assert _compile_and_run_c(work, "derive_chk", derive_chk_ir, rows) == [[n] for n in expected_chk]

        # Also test [Prog: S, Acc: D, Input: D] division (Acc defaults to 0 in slot 0)
        comp_sdd = cogen(VM_INTERP, "vm.fold", ["S", "D", "D"])
        sdd_sum_ir = comp_sdd.compile(sum_prog)
        assert _compile_and_run_c(work, "cogen_sdd_sum", sdd_sum_ir, rows) == [[n] for n in expected_sum]

        # Verify emitted Shen staged module evaluates cleanly alongside stage.shen
        staged_file = work / "staged_vm.shen"
        staged_file.write_text(compiler.shen_source)
        staged_res = shen_eval(
            [STAGE_SHEN, staged_file],
            ["(staged.vm.execute [[1 31] [3] [0] [2]] [(c-var 0)] (c-at (c-var 1)))"],
        )[0]
        validate_expr(_strip_lit(staged_res), 0)

    print(
        f"PASS: cogen differential check ({len(rows)} rows each for sum, checksum, "
        f"S/D/D division, derive.py oracle, and staged Shen output)"
    )


# ---------------------------------------------------------------------------
# 5. Sharing / Automatic `let`-Insertion Tooth
# ---------------------------------------------------------------------------

def test_sharing_let_insertion_tooth():
    # Case A: direct non-fold square(at(0))
    sq_src = "(define sq X -> (* X X))"
    sq_comp = cogen(sq_src, "sq", ["D"])
    sq_ir = sq_comp.compile()
    assert _count_op(sq_ir, "at") == 1, f"TOOTH FAILED: at(0) duplicated in sq IR: {sq_ir}"
    assert _count_op(sq_ir, "set") == 1, f"TOOTH FAILED: expected 1 slot binding in sq IR: {sq_ir}"

    # Case B: fold calling sq(X) on each input element at(cursor)
    fold_sq_src = """
(define sq
  X -> (* X X))

(define sum-sq
  Acc [] -> Acc
  Acc [X | Rest] -> (sum-sq (shen.mod (+ Acc (sq X)) 4294967296) Rest))
"""
    fold_comp = cogen(fold_sq_src, "sum-sq", ["S", "D"])
    fold_ir = fold_comp.compile(0)
    assert _count_op(fold_ir, "at") == 1, f"TOOTH FAILED: at(cursor) duplicated in fold IR: {fold_ir}"

    # Confirm the shared slot binding is inside the loop body before the mul
    loop_stmts = [s for s in fold_ir[1:] if isinstance(s, list) and s[0] == "while"][0][2]
    set_at_stmts = [
        s for s in loop_stmts[1:]
        if isinstance(s, list) and s[0] == "set" and s[2] == ["at", ["var", 1]]
    ]
    assert len(set_at_stmts) == 1, f"expected single `set` binding for at(cursor), got: {loop_stmts}"

    rows = [[], [3], [2, 5, 11], [1000, 2000, 3000]]
    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        assert _compile_and_run_c(work, "sq_bin", sq_ir, [[0], [7], [1234]]) == [[0], [49], [1522756]]
        expected = [[sum(x * x for x in row) % 2**32] for row in rows]
        assert _compile_and_run_c(work, "sum_sq_bin", fold_ir, rows) == expected
    print("PASS: sharing / automatic let-insertion tooth verified (single `set` binding for `at`)")


# ---------------------------------------------------------------------------
# 6. Frozen-Cogen Mutation Tooth
# ---------------------------------------------------------------------------

def test_frozen_cogen_mutation_tooth():
    rng = random.Random(999)
    rows = [[], [5, 8, 13], [2**32 - 1, 1]] + [
        [rng.randrange(2**32) for _ in range(n)] for n in range(1, 10)
    ]
    sum_seed, _, sum_prog = json.loads((ROOT / "examples/vm/sum.json").read_text())

    mutated_src = VM_INTERP.read_text().replace("(+ A B)", "(+ (+ A B) 1)")
    assert mutated_src != VM_INTERP.read_text(), "mutation failed to apply"

    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        mutated_file = work / "mutated_interpreter.shen"
        mutated_file.write_text(mutated_src)

        # Hold bta.py and cogen.py completely fixed; regenerate compiler from edited interpreter
        mut_compiler = cogen(mutated_file, "vm.fold", ["S", "S", "D"])
        mut_ir = mut_compiler.compile(sum_prog, sum_seed)

        expected_mut = [(sum(row) + len(row)) % 2**32 for row in rows]
        expected_orig = [sum(row) % 2**32 for row in rows]
        assert expected_mut != expected_orig

        assert _shen_vm_results(mutated_file, sum_prog, sum_seed, rows) == expected_mut
        assert _compile_and_run_c(work, "mut_sum", mut_ir, rows) == [[n] for n in expected_mut]
    print(f"PASS: frozen-cogen mutation tooth verified ({len(rows)} rows track edited add rule)")


def main():
    test_stage_shen_typechecks_and_evaluates()
    test_stage_error_teeth_rejected()
    test_bta_analysis_and_teeth()
    test_cogen_vm_differential()
    test_sharing_let_insertion_tooth()
    test_frozen_cogen_mutation_tooth()
    print("ALL PHASE 1.5 MODAL STAGING & COGEN TESTS + TEETH PASSED")


if __name__ == "__main__":
    main()
