"""Direct generating extension (`cogen`) for first-order Shen interpreters.

Given a first-order Shen interpreter and a binding-time division (via `bta.py`),
`cogen` performs a syntax-directed translation directly into a standalone Python
compiler module targeting `specializer/backend.py` IR, with automatic hash-consed
`let`-insertion / CSE sharing, plus an optional staged Shen module targeting
`scd/core/stage.shen`.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

from specializer.backend import normalize
from scd.core.bta import (
    AnnCall,
    AnnClause,
    AnnCons,
    AnnFunc,
    AnnIf,
    AnnLet,
    AnnLift,
    AnnLit,
    AnnPrim,
    AnnVar,
    AnnotatedProgram,
    BTAError,
    D,
    D_LIST,
    PCons,
    PLit,
    PS,
    PVar,
    S,
    Wildcard,
    analyze,
)


# ---------------------------------------------------------------------------
# Runtime support embedded into / shared with generated compilers
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Cons:
    head: object
    tail: object


def to_cons(value):
    """Convert Python lists/tuples into static Cons chains (None = [])."""
    if isinstance(value, (list, tuple)):
        res = None
        for item in reversed(value):
            res = Cons(to_cons(item), res)
        return res
    return value


def shen_mod(a: int, b: int) -> int:
    if b > a:
        return a
    if b <= 0:
        raise ValueError(f"invalid modulus {b}")
    return a % b


@dataclass(frozen=True)
class IRNode:
    op: str
    args: tuple

    def is_atom(self) -> bool:
        return self.op == "var"


class _Scope:
    def __init__(self, parent: _Scope | None = None):
        self.parent = parent
        self.cse: dict[tuple, IRNode] = {}
        self.created: list[IRNode] = []
        self.bound: dict[IRNode, int] = {}

    def lookup(self, key: tuple) -> IRNode | None:
        cur: _Scope | None = self
        while cur is not None:
            hit = cur.cse.get(key)
            if hit is not None:
                return hit
            cur = cur.parent
        return None

    def is_bound(self, node: IRNode) -> int | None:
        cur: _Scope | None = self
        while cur is not None:
            slot = cur.bound.get(node)
            if slot is not None:
                return slot
            cur = cur.parent
        return None


_PRIM_TO_IR = {
    "+": "add",
    "-": "sub",
    "*": "mul",
    "/": "div",
    "div": "div",
    "mod": "mod",
    "shen.mod": "mod",
    "u32": "u32",
    "=": "eq",
    "<": "lt",
    "<=": "le",
    "and": "and",
    "or": "or",
}


class IRBuilder:
    """Builds `specializer/backend.py` IR with hash-consed CSE and automatic `let`-insertion."""

    def __init__(self):
        self._next_slot = 0
        self.scope = _Scope(None)
        self.stmts: list = []

    def alloc_slot(self) -> int:
        slot = self._next_slot
        self._next_slot += 1
        return slot

    def push_scope(self, *, inherit_cse: bool = True) -> tuple[_Scope, list]:
        old_scope = self.scope
        old_stmts = self.stmts
        self.scope = _Scope(old_scope if inherit_cse else None)
        self.stmts = []
        return old_scope, old_stmts

    def pop_scope(self, saved: tuple[_Scope, list]) -> list:
        body = self.stmts
        self.scope, self.stmts = saved
        return body

    def lit(self, value) -> int:
        if isinstance(value, bool):
            return 1 if value else 0
        if isinstance(value, int):
            return value
        raise TypeError(f"cannot lift non-integer static value {value!r} to IR")

    def var(self, slot: int) -> IRNode:
        return IRNode("var", (slot,))

    def _intern(self, op: str, args: tuple) -> IRNode:
        key = (op, args)
        hit = self.scope.lookup(key)
        if hit is not None:
            return hit
        node = IRNode(op, args)
        self.scope.cse[key] = node
        self.scope.created.append(node)
        return node

    def len(self) -> IRNode:
        return self._intern("len", ())

    def at(self, index) -> IRNode:
        return self._intern("at", (index,))

    def op(self, shen_op: str, *args):
        if shen_op == ">":
            return self.op("<", args[1], args[0])
        if shen_op == ">=":
            return self.op("<=", args[1], args[0])
        if shen_op == "not":
            return self.op("=", args[0], 0)
        ir_op = _PRIM_TO_IR[shen_op]
        # Constant-fold pure integer expressions at compile time
        if all(type(a) is int for a in args):
            if ir_op == "add":
                return args[0] + args[1]
            if ir_op == "sub":
                return args[0] - args[1]
            if ir_op == "mul":
                return args[0] * args[1]
            if ir_op == "u32":
                return args[0] % (1 << 32)
            if ir_op == "mod" and args[1] != 0:
                return shen_mod(args[0], args[1]) if shen_op == "shen.mod" else args[0] % args[1]
            if ir_op == "eq":
                return 1 if args[0] == args[1] else 0
            if ir_op == "lt":
                return 1 if args[0] < args[1] else 0
            if ir_op == "le":
                return 1 if args[0] <= args[1] else 0
        return self._intern(ir_op, tuple(args))

    def cond(self, cond_expr, then_fn, else_fn) -> IRNode:
        """Emit a residual `if` joining both arms into a fresh scalar slot."""
        cond_ir = self.materialize_roots([cond_expr])[0]
        res_slot = self.alloc_slot()

        saved = self.push_scope(inherit_cse=True)
        t_val = then_fn()
        t_ir = self.materialize_roots([t_val])[0]
        self.stmts.append(["set", res_slot, t_ir])
        then_stmts = self.pop_scope(saved)

        saved = self.push_scope(inherit_cse=True)
        e_val = else_fn()
        e_ir = self.materialize_roots([e_val])[0]
        self.stmts.append(["set", res_slot, e_ir])
        else_stmts = self.pop_scope(saved)

        self.stmts.append(["if", cond_ir, ["seq", *then_stmts], ["seq", *else_stmts]])
        return self.var(res_slot)

    def materialize_roots(self, roots: list) -> list:
        """Bind any shared (use-count >= 2) compound IRNodes in this scope to slots,
        emitting `["set", slot, expr]` once in topological order, then return raw IR trees."""
        uses: dict[IRNode, int] = {}

        def count(expr):
            if not isinstance(expr, IRNode) or expr.is_atom():
                return
            if self.scope.is_bound(expr) is not None:
                return
            uses[expr] = uses.get(expr, 0) + 1
            if uses[expr] == 1:
                for arg in expr.args:
                    count(arg)

        for r in roots:
            count(r)

        def to_ir(expr, *, skip_self: IRNode | None = None):
            if type(expr) is int:
                return expr
            if isinstance(expr, IRNode):
                if expr.op == "var":
                    return ["var", expr.args[0]]
                if expr is not skip_self:
                    slot = self.scope.is_bound(expr)
                    if slot is not None:
                        return ["var", slot]
                return [expr.op, *(to_ir(a) for a in expr.args)]
            raise TypeError(f"unexpected IR expression: {expr!r}")

        # Emit shared nodes in topological creation order
        for node in self.scope.created:
            if uses.get(node, 0) >= 2 and self.scope.is_bound(node) is None:
                rhs = to_ir(node, skip_self=node)
                slot = self.alloc_slot()
                self.scope.bound[node] = slot
                self.stmts.append(["set", slot, rhs])

        return [to_ir(r) for r in roots]

    def emit_set(self, slot: int, expr) -> None:
        val = self.materialize_roots([expr])[0]
        self.stmts.append(["set", slot, val])

    def emit_out(self, expr) -> None:
        val = self.materialize_roots([expr])[0]
        self.stmts.append(["emit", val])


# ---------------------------------------------------------------------------
# Code generation helpers (BTA AST -> standalone Python compiler source)
# ---------------------------------------------------------------------------

def _safe_id(name: str) -> str:
    return "fn_" + re.sub(r"[^A-Za-z0-9_]", "_", name)


def _var_id(name: str) -> str:
    return "v_" + re.sub(r"[^A-Za-z0-9_]", "_", name)


def _emit_pattern_match(pat, target_expr: str, conds: list[str], binds: list[tuple[str, str]]) -> None:
    if isinstance(pat, Wildcard):
        return
    if isinstance(pat, PVar):
        binds.append((_var_id(pat.name), target_expr))
        return
    if isinstance(pat, PLit):
        if pat.value is None:
            conds.append(f"({target_expr} is None)")
        else:
            conds.append(f"({target_expr} == {pat.value!r})")
        return
    if isinstance(pat, PCons):
        conds.append(f"isinstance({target_expr}, Cons)")
        _emit_pattern_match(pat.head, f"{target_expr}.head", conds, binds)
        _emit_pattern_match(pat.tail, f"{target_expr}.tail", conds, binds)
        return
    raise BTAError(f"unsupported pattern in cogen: {pat!r}")


_STATIC_BINOPS = {
    "+": "({0} + {1})",
    "-": "({0} - {1})",
    "*": "({0} * {1})",
    "/": "({0} // {1})",
    "div": "({0} // {1})",
    "mod": "({0} % {1})",
    "shen.mod": "shen_mod({0}, {1})",
    "=": "({0} == {1})",
    "<": "({0} < {1})",
    "<=": "({0} <= {1})",
    ">": "({0} > {1})",
    ">=": "({0} >= {1})",
    "and": "({0} and {1})",
    "or": "({0} or {1})",
}


def _emit_expr(expr, ann: AnnotatedProgram, indent: int) -> str:
    if isinstance(expr, AnnLit):
        return repr(expr.value)
    if isinstance(expr, AnnVar):
        return _var_id(expr.name)
    if isinstance(expr, AnnLift):
        inner = _emit_expr(expr.expr, ann, indent)
        return f"builder.lit({inner})"
    if isinstance(expr, AnnCons):
        h = _emit_expr(expr.head, ann, indent)
        t = _emit_expr(expr.tail, ann, indent)
        return f"Cons({h}, {t})"
    if isinstance(expr, AnnPrim):
        args = [_emit_expr(a, ann, indent) for a in expr.args]
        if expr.bt == S:
            if expr.op == "not":
                return f"(not {args[0]})"
            if expr.op == "u32":
                return f"({args[0]} % 4294967296)"
            if expr.op == "length":
                return f"_cons_len({args[0]})"
            return _STATIC_BINOPS[expr.op].format(*args)
        # Dynamic primitive -> IRBuilder constructor
        if expr.op == "length":
            return "builder.len()"
        return f"builder.op({expr.op!r}, {', '.join(args)})"
    if isinstance(expr, AnnCall):
        callee = ann.functions[expr.func]
        args = [_emit_expr(a, ann, indent) for a in expr.args]
        if _needs_builder(callee):
            return f"{_safe_id(expr.func)}(builder, {', '.join(args)})"
        return f"{_safe_id(expr.func)}({', '.join(args)})"
    if isinstance(expr, AnnIf):
        c = _emit_expr(expr.cond, ann, indent)
        t = _emit_expr(expr.then_branch, ann, indent)
        e = _emit_expr(expr.else_branch, ann, indent)
        if expr.cond.bt == S:
            return f"({t} if {c} else {e})"
        return f"builder.cond({c}, lambda: {t}, lambda: {e})"
    if isinstance(expr, AnnLet):
        # Nested lambda chain to stay expression-oriented cleanly
        cur = _emit_expr(expr.body, ann, indent)
        for var, rhs in reversed(expr.bindings):
            r = _emit_expr(rhs, ann, indent)
            cur = f"(lambda {_var_id(var)}: {cur})({r})"
        return cur
    raise BTAError(f"unsupported annotated expr in cogen: {expr!r}")


def _needs_builder(fn: AnnFunc) -> bool:
    return fn.return_bt != S or any(bt != S for bt in fn.param_bts)


def _generate_python(ann: AnnotatedProgram) -> str:
    lines: list[str] = [
        '"""Standalone compiler generated by scd.core.cogen."""',
        "from specializer.backend import normalize",
        "from scd.core.cogen import Cons, IRBuilder, shen_mod, to_cons",
        "",
        "def _cons_len(xs):",
        "    n = 0",
        "    while isinstance(xs, Cons):",
        "        n += 1",
        "        xs = xs.tail",
        "    return n",
        "",
    ]

    # Emit helper functions (all non-fold functions)
    for name, fn in ann.functions.items():
        if fn.fold_info is not None:
            continue
        params = [f"_p{i}" for i in range(len(fn.param_bts))]
        sig = ["builder", *params] if _needs_builder(fn) else params
        lines.append(f"def {_safe_id(name)}({', '.join(sig)}):")
        for cl in fn.clauses:
            conds: list[str] = []
            binds: list[tuple[str, str]] = []
            for i, pat in enumerate(cl.patterns):
                _emit_pattern_match(pat, f"_p{i}", conds, binds)
            cond_str = " and ".join(conds) if conds else "True"
            lines.append(f"    if {cond_str}:")
            for vname, vexpr in binds:
                lines.append(f"        {vname} = {vexpr}")
            if cl.guard is not None:
                g = _emit_expr(cl.guard, ann, 8)
                lines.append(f"        if {g}:")
                body = _emit_expr(cl.body, ann, 12)
                lines.append(f"            return {body}")
            else:
                body = _emit_expr(cl.body, ann, 8)
                lines.append(f"        return {body}")
        lines.append(f"    raise ValueError('no matching clause in {name}')")
        lines.append("")

    # Emit entry `compile_program(*static_args)`
    entry_fn = ann.functions[ann.entry]
    static_indices = [i for i, bt in enumerate(ann.entry_division) if bt == S]
    static_params = [f"_s{i}" for i in static_indices]
    lines.append(f"def compile_program({', '.join(static_params)}):")
    for i in static_indices:
        lines.append(f"    _s{i} = to_cons(_s{i})")
    lines.append("    builder = IRBuilder()")

    if entry_fn.fold_info is not None:
        fi = entry_fn.fold_info
        base_cl = entry_fn.clauses[fi.base_clause_idx]
        step_cl = entry_fn.clauses[fi.step_clause_idx]
        recur_call: AnnCall = step_cl.body

        # Partition non-list parameters into loop-invariant static vs loop-carried dynamic
        loop_carried: list[int] = []
        invariant_static: list[int] = []
        for i in range(len(entry_fn.param_bts)):
            if i == fi.list_param:
                continue
            pat = step_cl.patterns[i]
            arg = recur_call.args[i]
            is_unchanged = (
                entry_fn.param_bts[i] == S
                and isinstance(pat, PVar)
                and isinstance(arg, AnnVar)
                and arg.name == pat.name
            )
            if is_unchanged:
                invariant_static.append(i)
            else:
                loop_carried.append(i)

        # Allocate scalar slots for loop-carried variables and cursor
        slot_vars: dict[int, str] = {}
        for i in loop_carried:
            sv = f"_slot_{i}"
            slot_vars[i] = sv
            lines.append(f"    {sv} = builder.alloc_slot()")
            if ann.entry_division[i] == S:
                lines.append(f"    builder.emit_set({sv}, builder.lit(_s{i}))")
        lines.append("    _cursor = builder.alloc_slot()")

        # Open loop body scope (no CSE across loop iterations)
        lines.append("    _saved = builder.push_scope(inherit_cse=False)")
        # Bind step clause pattern variables
        for i in invariant_static:
            pat = step_cl.patterns[i]
            if isinstance(pat, PVar):
                lines.append(f"    {_var_id(pat.name)} = _s{i}")
        for i in loop_carried:
            pat = step_cl.patterns[i]
            if isinstance(pat, PVar):
                lines.append(f"    {_var_id(pat.name)} = builder.var({slot_vars[i]})")
        lines.append(f"    {_var_id(fi.head_var)} = builder.at(builder.var(_cursor))")

        # Evaluate all next-state expressions before mutating any loop slot
        next_exprs = []
        for i in loop_carried:
            nv = f"_next_{i}"
            expr_code = _emit_expr(recur_call.args[i], ann, 4)
            lines.append(f"    {nv} = {expr_code}")
            next_exprs.append(nv)

        if next_exprs:
            lines.append(f"    _next_ir = builder.materialize_roots([{', '.join(next_exprs)}])")
            if len(loop_carried) == 1:
                i = loop_carried[0]
                lines.append(f"    builder.stmts.append(['set', {slot_vars[i]}, _next_ir[0]])")
            else:
                temps = []
                for idx, i in enumerate(loop_carried):
                    tv = f"_tmp_{i}"
                    temps.append((tv, i))
                    lines.append(f"    {tv} = builder.alloc_slot()")
                    lines.append(f"    builder.stmts.append(['set', {tv}, _next_ir[{idx}]])")
                for tv, i in temps:
                    lines.append(f"    builder.stmts.append(['set', {slot_vars[i]}, ['var', {tv}]])")

        lines.append("    builder.stmts.append(['set', _cursor, ['add', ['var', _cursor], 1]])")
        lines.append("    _loop_body = builder.pop_scope(_saved)")
        lines.append("    builder.stmts.append(['while', ['lt', ['var', _cursor], ['len']], ['seq', *_loop_body]])")

        # Base case answer
        for i in invariant_static:
            pat = base_cl.patterns[i]
            if isinstance(pat, PVar):
                lines.append(f"    {_var_id(pat.name)} = _s{i}")
        for i in loop_carried:
            pat = base_cl.patterns[i]
            if isinstance(pat, PVar):
                lines.append(f"    {_var_id(pat.name)} = builder.var({slot_vars[i]})")
        ans_code = _emit_expr(base_cl.body, ann, 4)
        lines.append(f"    builder.emit_out({ans_code})")
        lines.append("    return normalize(['seq', *builder.stmts])")
    else:
        # Non-fold entry: dynamic scalar inputs come from input[0], input[1], ...
        call_args = []
        dyn_idx = 0
        for i, bt in enumerate(ann.entry_division):
            if bt == S:
                call_args.append(f"_s{i}")
            else:
                call_args.append(f"builder.at({dyn_idx})")
                dyn_idx += 1
        if _needs_builder(entry_fn):
            call_str = f"{_safe_id(ann.entry)}(builder, {', '.join(call_args)})"
        else:
            call_str = f"builder.lit({_safe_id(ann.entry)}({', '.join(call_args)}))"
        lines.append(f"    _ans = {call_str}")
        lines.append("    builder.emit_out(_ans)")
        lines.append("    return normalize(['seq', *builder.stmts])")

    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Optional staged Shen module emitter targeting `scd/core/stage.shen`
# ---------------------------------------------------------------------------

_SHEN_STAGE_PRIMS = {
    "+": "c-add",
    "-": "c-sub",
    "*": "c-mul",
    "/": "c-div",
    "div": "c-div",
    "mod": "c-mod",
    "shen.mod": "c-mod",
    "u32": "c-u32",
    "=": "c-eq",
    "<": "c-lt",
    "<=": "c-le",
    "and": "c-and",
    "or": "c-or",
}


def _shen_pat(pat) -> str:
    if isinstance(pat, Wildcard):
        return "_"
    if isinstance(pat, PVar):
        return pat.name
    if isinstance(pat, PLit):
        if pat.value is None:
            return "[]"
        if isinstance(pat.value, bool):
            return "true" if pat.value else "false"
        return str(pat.value)
    if isinstance(pat, PCons):
        items = []
        cur = pat
        while isinstance(cur, PCons):
            items.append(_shen_pat(cur.head))
            cur = cur.tail
        if isinstance(cur, PLit) and cur.value is None:
            return "[" + " ".join(items) + "]"
        return "[" + " ".join(items) + " | " + _shen_pat(cur) + "]"
    return str(pat)


def _shen_expr(expr) -> str:
    if isinstance(expr, AnnLit):
        if expr.value is None:
            return "[]"
        if isinstance(expr.value, bool):
            return "true" if expr.value else "false"
        return str(expr.value)
    if isinstance(expr, AnnVar):
        return expr.name
    if isinstance(expr, AnnLift):
        return f"(c-lit {_shen_expr(expr.expr)})"
    if isinstance(expr, AnnCons):
        return f"[{_shen_expr(expr.head)} | {_shen_expr(expr.tail)}]"
    if isinstance(expr, AnnPrim):
        args = " ".join(_shen_expr(a) for a in expr.args)
        if expr.bt == S:
            return f"({expr.op} {args})"
        if expr.op == "length":
            return "(c-len)"
        sop = _SHEN_STAGE_PRIMS.get(expr.op, expr.op)
        return f"({sop} {args})"
    if isinstance(expr, AnnCall):
        args = " ".join(_shen_expr(a) for a in expr.args)
        return f"(staged.{expr.func} {args})"
    if isinstance(expr, AnnIf):
        c, t, e = _shen_expr(expr.cond), _shen_expr(expr.then_branch), _shen_expr(expr.else_branch)
        if expr.cond.bt == S:
            return f"(if {c} {t} {e})"
        return f"(c-if {c} {t} {e})"
    if isinstance(expr, AnnLet):
        parts = " ".join(f"{v} {_shen_expr(r)}" for v, r in expr.bindings)
        return f"(let {parts} {_shen_expr(expr.body)})"
    return str(expr)


def _generate_shen(ann: AnnotatedProgram) -> str:
    lines = ["\\\\ Staged Shen module generated by scd.core.cogen (requires scd/core/stage.shen)."]
    for name, fn in ann.functions.items():
        if fn.fold_info is not None:
            continue
        lines.append(f"(define staged.{name}")
        for cl in fn.clauses:
            pats = " ".join(_shen_pat(p) for p in cl.patterns)
            body = _shen_expr(cl.body)
            lines.append(f"  {pats} -> {body}")
        lines[-1] += ")"
        lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

class GeneratedCompiler:
    """Runnable standalone compiler emitted by `cogen`."""

    def __init__(self, ann: AnnotatedProgram, python_source: str, shen_source: str, fn):
        self.bta = ann
        self.python_source = python_source
        self.shen_source = shen_source
        self._compile_fn = fn
        self.num_static_args = sum(1 for bt in ann.entry_division if bt == S)

    def compile(self, *static_args):
        """Run the generated compiler on static arguments and return normalized IR.

        Accepts either positional static arguments `compile(prog, seed)` or, when
        `num_static_args >= 2`, a single list/tuple `compile([prog, seed])`.
        """
        if len(static_args) == self.num_static_args:
            args = static_args
        elif (
            len(static_args) == 1
            and isinstance(static_args[0], (list, tuple))
            and len(static_args[0]) == self.num_static_args
        ):
            args = tuple(static_args[0])
        else:
            raise TypeError(
                f"compiler for {self.bta.entry} expects {self.num_static_args} static argument(s), "
                f"got {len(static_args)}"
            )
        return self._compile_fn(*args)


def cogen(source: str | Path | AnnotatedProgram, entry: str | None = None, division=None) -> GeneratedCompiler:
    """Direct generating extension (2nd/3rd Futamura projection).

    Takes either an `AnnotatedProgram` from `bta.analyze`, or `(source, entry, division)`.
    Returns a `GeneratedCompiler` whose `.compile(...)` emits normalized
    `specializer/backend.py` IR.
    """
    if isinstance(source, AnnotatedProgram):
        ann = source
    else:
        if entry is None or division is None:
            raise ValueError("cogen requires `entry` and `division` when given Shen source")
        ann = analyze(source, entry, division)

    py_src = _generate_python(ann)
    shen_src = _generate_shen(ann)
    ns: dict = {}
    exec(compile(py_src, f"<cogen:{ann.entry}>", "exec"), ns)
    return GeneratedCompiler(ann, py_src, shen_src, ns["compile_program"])
