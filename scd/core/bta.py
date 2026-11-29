"""Offline Binding-Time Analysis (BTA) for first-order Shen.

Parses ordinary first-order Shen `(define ...)` forms, propagates binding times
over the finite lattice {S < PS < D} (plus D_LIST for structural fold inputs)
to a fixed point, inserts explicit `AnnLift` markers where S flows into D, and
rejects invalid binding-time flows with `BTAError`.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

S = "S"            # Static (compile-time known)
PS = "PS"          # Partially static list (static cons spine, dynamic scalar elements)
D = "D"            # Dynamic scalar (runtime int64 / bool)
D_LIST = "D_LIST"  # Dynamic input list (structural fold parameter only)

PRIMITIVES = frozenset({
    "+", "-", "*", "/", "shen.mod", "mod", "div", "u32",
    "=", "<", "<=", ">", ">=",
    "and", "or", "not",
})


class BTAError(ValueError):
    """Raised when a program or division violates offline binding-time rules."""


# ---------------------------------------------------------------------------
# Surface first-order Shen AST
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Wildcard:
    pass


@dataclass(frozen=True)
class PVar:
    name: str


@dataclass(frozen=True)
class PLit:
    value: int | bool | str | None  # None denotes empty list []


@dataclass(frozen=True)
class PCons:
    head: object
    tail: object


@dataclass(frozen=True)
class Lit:
    value: int | bool | str | None


@dataclass(frozen=True)
class Var:
    name: str


@dataclass(frozen=True)
class Cons:
    head: object
    tail: object


@dataclass(frozen=True)
class Call:
    op: str
    args: tuple


@dataclass(frozen=True)
class If:
    cond: object
    then_branch: object
    else_branch: object


@dataclass(frozen=True)
class Let:
    bindings: tuple[tuple[str, object], ...]
    body: object


@dataclass(frozen=True)
class Clause:
    patterns: tuple
    body: object
    guard: object = None


@dataclass(frozen=True)
class FuncDef:
    name: str
    arity: int
    clauses: tuple[Clause, ...]


# ---------------------------------------------------------------------------
# BTA-annotated AST
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AnnLit:
    value: int | bool | str | None
    bt: str


@dataclass(frozen=True)
class AnnVar:
    name: str
    bt: str


@dataclass(frozen=True)
class AnnCons:
    head: object
    tail: object
    bt: str


@dataclass(frozen=True)
class AnnLift:
    expr: object
    bt: str = D


@dataclass(frozen=True)
class AnnPrim:
    op: str
    args: tuple
    bt: str


@dataclass(frozen=True)
class AnnCall:
    func: str
    args: tuple
    bt: str


@dataclass(frozen=True)
class AnnIf:
    cond: object
    then_branch: object
    else_branch: object
    bt: str


@dataclass(frozen=True)
class AnnLet:
    bindings: tuple[tuple[str, object], ...]
    body: object
    bt: str


@dataclass(frozen=True)
class FoldInfo:
    list_param: int
    base_clause_idx: int
    step_clause_idx: int
    head_var: str
    tail_var: str


@dataclass(frozen=True)
class AnnClause:
    patterns: tuple
    pattern_bts: tuple[str, ...]
    body: object
    guard: object = None


@dataclass(frozen=True)
class AnnFunc:
    name: str
    param_bts: tuple[str, ...]
    return_bt: str
    clauses: tuple[AnnClause, ...]
    fold_info: FoldInfo | None = None


@dataclass(frozen=True)
class AnnotatedProgram:
    entry: str
    entry_division: tuple[str, ...]
    functions: dict[str, AnnFunc]


# ---------------------------------------------------------------------------
# Shen Parser
# ---------------------------------------------------------------------------

_COMMENT_BLOCK = re.compile(r"\\\*.*?\*\\", re.S)
_COMMENT_LINE = re.compile(r"\\\\[^\n]*")
_TOKEN = re.compile(r'"[^"]*"|[()\[\]|]|[^\s()\[\]|"]+')


def _is_var_name(token: str) -> bool:
    return isinstance(token, str) and len(token) > 0 and token[0].isupper()


def _parse_atom(token: str) -> int | bool | str:
    if token == "true":
        return True
    if token == "false":
        return False
    if re.fullmatch(r"-?\d+", token):
        return int(token)
    return token


def _to_pattern(raw) -> object:
    if raw is None:
        return PLit(None)
    if isinstance(raw, tuple) and len(raw) == 3 and raw[0] == "__cons__":
        return PCons(_to_pattern(raw[1]), _to_pattern(raw[2]))
    if isinstance(raw, tuple):
        raise BTAError(f"invalid pattern form: {raw!r}")
    if raw == "_":
        return Wildcard()
    if isinstance(raw, str) and _is_var_name(raw):
        return PVar(raw)
    return PLit(raw)


def _to_expr(raw) -> object:
    if raw is None:
        return Lit(None)
    if isinstance(raw, tuple) and len(raw) == 3 and raw[0] == "__cons__":
        return Cons(_to_expr(raw[1]), _to_expr(raw[2]))
    if isinstance(raw, tuple):
        if not raw:
            raise BTAError("empty call form ()")
        head = raw[0]
        if head == "if":
            if len(raw) != 4:
                raise BTAError(f"if expects 3 arguments, got {len(raw) - 1}")
            return If(_to_expr(raw[1]), _to_expr(raw[2]), _to_expr(raw[3]))
        if head == "let":
            if len(raw) < 4 or len(raw) % 2 != 0:
                raise BTAError(f"invalid let form: {raw!r}")
            bindings = []
            for i in range(1, len(raw) - 1, 2):
                var = raw[i]
                if not (isinstance(var, str) and _is_var_name(var)):
                    raise BTAError(f"let binding must be a variable, got {var!r}")
                bindings.append((var, _to_expr(raw[i + 1])))
            return Let(tuple(bindings), _to_expr(raw[-1]))
        if not isinstance(head, str):
            raise BTAError(f"first-order call requires symbol operator, got {head!r}")
        return Call(head, tuple(_to_expr(a) for a in raw[1:]))
    if isinstance(raw, str) and _is_var_name(raw):
        return Var(raw)
    return Lit(raw)


def parse_shen(source: str | Path) -> dict[str, FuncDef]:
    """Parse ordinary first-order Shen `(define ...)` definitions."""
    text = source.read_text() if isinstance(source, Path) else source
    text = _COMMENT_BLOCK.sub("", text)
    text = _COMMENT_LINE.sub("", text)
    tokens = _TOKEN.findall(text)
    pos = 0

    def read_raw():
        nonlocal pos
        if pos >= len(tokens):
            raise BTAError("unexpected end of Shen source")
        tok = tokens[pos]
        pos += 1
        if tok == "(":
            items = []
            while pos < len(tokens) and tokens[pos] != ")":
                items.append(read_raw())
            if pos >= len(tokens):
                raise BTAError("unclosed '('")
            pos += 1
            return tuple(items)
        if tok == "[":
            items = []
            tail = None
            while pos < len(tokens) and tokens[pos] != "]":
                if tokens[pos] == "|":
                    pos += 1
                    tail = read_raw()
                    if pos >= len(tokens) or tokens[pos] != "]":
                        raise BTAError("expected ']' after list tail")
                    break
                items.append(read_raw())
            if pos >= len(tokens):
                raise BTAError("unclosed '['")
            pos += 1
            res = tail
            for item in reversed(items):
                res = ("__cons__", item, res)
            return res
        if tok in (")", "]", "|"):
            raise BTAError(f"unexpected token {tok!r}")
        return _parse_atom(tok)

    defs: dict[str, FuncDef] = {}
    while pos < len(tokens):
        form = read_raw()
        if not (isinstance(form, tuple) and form and form[0] == "define"):
            raise BTAError(f"expected (define ...), got {form!r}")
        if len(form) < 4 or not isinstance(form[1], str):
            raise BTAError(f"malformed define: {form!r}")
        name = form[1]
        idx = 2
        # Skip optional type signature { ... } if present
        if idx < len(form) and form[idx] == "{":
            while idx < len(form) and form[idx] != "}":
                idx += 1
            idx += 1
        clauses = []
        arity = None
        while idx < len(form):
            try:
                arrow = form.index("->", idx)
            except ValueError as exc:
                raise BTAError(f"missing '->' in definition of {name}") from exc
            pats = tuple(_to_pattern(p) for p in form[idx:arrow])
            if arity is None:
                arity = len(pats)
            elif len(pats) != arity:
                raise BTAError(f"inconsistent arity in {name}: expected {arity}, got {len(pats)}")
            if arrow + 1 >= len(form):
                raise BTAError(f"missing clause body in {name}")
            body = _to_expr(form[arrow + 1])
            idx = arrow + 2
            guard = None
            if idx < len(form) and form[idx] == "where":
                if idx + 1 >= len(form):
                    raise BTAError(f"missing guard after 'where' in {name}")
                guard = _to_expr(form[idx + 1])
                idx += 2
            clauses.append(Clause(pats, body, guard))
        if not clauses:
            raise BTAError(f"empty definition for {name}")
        defs[name] = FuncDef(name, arity, tuple(clauses))
    return defs


# ---------------------------------------------------------------------------
# Lattice & Fold Detection
# ---------------------------------------------------------------------------

def join_bt(a: str, b: str, *, context: str = "") -> str:
    if a == b:
        return a
    if a == S:
        return b
    if b == S:
        return a
    if D_LIST in (a, b):
        raise BTAError(f"cannot join dynamic input list with {a if b == D_LIST else b} ({context})")
    return D


def _detect_fold(fn: FuncDef, division: tuple[str, ...]) -> FoldInfo | None:
    """Detect structural tail recursion over a single dynamic input list."""
    if len(fn.clauses) != 2:
        return None
    candidates = []
    for param_idx, bt in enumerate(division):
        if bt != D:
            continue
        for base_i, step_i in ((0, 1), (1, 0)):
            base_c = fn.clauses[base_i]
            step_c = fn.clauses[step_i]
            if base_c.guard is not None or step_c.guard is not None:
                continue
            if base_c.patterns[param_idx] != PLit(None):
                continue
            step_pat = step_c.patterns[param_idx]
            if not (isinstance(step_pat, PCons)
                    and isinstance(step_pat.head, PVar)
                    and isinstance(step_pat.tail, PVar)):
                continue
            if not (isinstance(step_c.body, Call)
                    and step_c.body.op == fn.name
                    and len(step_c.body.args) == fn.arity
                    and step_c.body.args[param_idx] == Var(step_pat.tail.name)):
                continue
            candidates.append(FoldInfo(
                list_param=param_idx,
                base_clause_idx=base_i,
                step_clause_idx=step_i,
                head_var=step_pat.head.name,
                tail_var=step_pat.tail.name,
            ))
    if len(candidates) == 1:
        return candidates[0]
    return None


def _normalize_division(fn: FuncDef, division) -> tuple[str, ...]:
    if isinstance(division, dict):
        # Support either positional int keys or parameter-name keys from the first clause.
        if all(isinstance(k, int) for k in division):
            div = tuple(division[i] for i in range(fn.arity))
        else:
            # Map parameter names from step/first clause PVar patterns
            names = []
            for p_idx in range(fn.arity):
                found = None
                for cl in fn.clauses:
                    pat = cl.patterns[p_idx]
                    if isinstance(pat, PVar):
                        found = pat.name
                        break
                names.append(found)
            if len(division) != fn.arity:
                raise BTAError(f"division for {fn.name} expects {fn.arity} entries, got {len(division)}")
            div = []
            for p_idx, name in enumerate(names):
                if name in division:
                    div.append(division[name])
                else:
                    raise BTAError(
                        f"cannot map division key for parameter {p_idx} ({name!r}) of {fn.name}; "
                        f"pass a positional list/tuple of 'S'/'D'"
                    )
            div = tuple(div)
    else:
        div = tuple(division)
    if len(div) != fn.arity:
        raise BTAError(f"division for {fn.name} has length {len(div)}, expected {fn.arity}")
    for i, bt in enumerate(div):
        if bt not in (S, D):
            raise BTAError(f"invalid binding time {bt!r} at position {i} of {fn.name}; expected 'S' or 'D'")
    return div


def _bind_pattern(pat, bt: str, env: dict[str, str], *, fn_name: str, allow_d_list: bool = False) -> None:
    if isinstance(pat, Wildcard):
        return
    if isinstance(pat, PVar):
        if pat.name in env:
            raise BTAError(f"repeated pattern variable '{pat.name}' in {fn_name}")
        env[pat.name] = bt
        return
    if isinstance(pat, PLit):
        if pat.value is None:  # []
            if bt == D_LIST and allow_d_list:
                return
            if bt in (S, PS):
                return
            raise BTAError(
                f"cannot statically match dynamic value against '[]' in {fn_name} "
                f"(binding time is {bt})"
            )
        if bt == D_LIST:
            raise BTAError(f"cannot match dynamic input list against scalar {pat.value!r} in {fn_name}")
        if bt == PS:
            raise BTAError(f"cannot match list against scalar {pat.value!r} in {fn_name}")
        if bt == D:
            raise BTAError(
                f"cannot statically dispatch on dynamic scalar pattern {pat.value!r} in {fn_name}; "
                f"use explicit (if (= X ...) ...) for runtime branching"
            )
        return
    if isinstance(pat, PCons):
        if bt == D_LIST and allow_d_list:
            _bind_pattern(pat.head, D, env, fn_name=fn_name)
            _bind_pattern(pat.tail, D_LIST, env, fn_name=fn_name)
            return
        if bt == S:
            _bind_pattern(pat.head, S, env, fn_name=fn_name)
            _bind_pattern(pat.tail, S, env, fn_name=fn_name)
            return
        if bt == PS:
            # Static spine, dynamic scalar elements
            _bind_pattern(pat.head, D, env, fn_name=fn_name)
            _bind_pattern(pat.tail, PS, env, fn_name=fn_name)
            return
        raise BTAError(
            f"cannot statically destructure dynamic value with cons pattern in {fn_name} "
            f"(binding time is {bt})"
        )
    raise BTAError(f"unknown pattern node {pat!r}")


def _lift_if_needed(expr, target_bt: str, *, context: str):
    if expr.bt == target_bt:
        return expr
    if expr.bt == S and target_bt == D:
        return AnnLift(expr, D)
    if expr.bt == S and target_bt == PS:
        # Empty list [] or static list flowing into PS: lift static list elements if needed
        return expr
    raise BTAError(f"cannot coerce binding time {expr.bt} to {target_bt} ({context})")


def _lift_static_list_to_ps(expr):
    """Promote an S list expression to PS by lifting its scalar elements."""
    if isinstance(expr, AnnLit) and expr.value is None:
        return AnnLit(None, PS)
    if isinstance(expr, AnnCons):
        head = expr.head if expr.head.bt == D else AnnLift(expr.head, D)
        tail = _lift_static_list_to_ps(expr.tail) if expr.tail.bt == S else expr.tail
        return AnnCons(head, tail, PS)
    return expr


# ---------------------------------------------------------------------------
# Fixed-point BTA
# ---------------------------------------------------------------------------

def analyze(source: str | Path | dict[str, FuncDef], entry: str, division) -> AnnotatedProgram:
    """Run offline Binding-Time Analysis from `entry` with initial `division`.

    Returns an `AnnotatedProgram` with fixed-point binding times and explicit
    `AnnLift` nodes wherever static values flow into dynamic positions.
    """
    defs = source if isinstance(source, dict) else parse_shen(source)
    if entry not in defs:
        raise BTAError(f"entry function '{entry}' not found in definitions")
    entry_fn = defs[entry]
    entry_div = _normalize_division(entry_fn, division)
    fold_info = _detect_fold(entry_fn, entry_div)

    init_entry_bts = list(entry_div)
    if fold_info is not None:
        init_entry_bts[fold_info.list_param] = D_LIST

    param_bts: dict[str, list[str]] = {
        name: (list(init_entry_bts) if name == entry else [S] * fn.arity)
        for name, fn in defs.items()
    }
    ret_bts: dict[str, str] = {name: S for name in defs}
    reachable: set[str] = {entry}

    def annotate_expr(expr, env: dict[str, str], fn_name: str, record_calls: bool):
        if isinstance(expr, Lit):
            return AnnLit(expr.value, S)
        if isinstance(expr, Var):
            if expr.name not in env:
                raise BTAError(f"unbound variable '{expr.name}' in {fn_name}")
            return AnnVar(expr.name, env[expr.name])
        if isinstance(expr, Cons):
            ah = annotate_expr(expr.head, env, fn_name, record_calls)
            at = annotate_expr(expr.tail, env, fn_name, record_calls)
            if at.bt in (D, D_LIST):
                raise BTAError(f"cannot cons onto dynamic tail ({at.bt}) in {fn_name}")
            if ah.bt == D_LIST:
                raise BTAError(f"cannot store dynamic input list inside a list in {fn_name}")
            if ah.bt == S and at.bt == S:
                return AnnCons(ah, at, S)
            # Partially static list: static spine, uniform D elements
            lifted_h = AnnLift(ah, D) if ah.bt == S else ah
            if lifted_h.bt != D:
                raise BTAError(f"unsupported element binding time {lifted_h.bt} in PS list in {fn_name}")
            lifted_t = _lift_static_list_to_ps(at) if at.bt == S else at
            return AnnCons(lifted_h, lifted_t, PS)
        if isinstance(expr, If):
            ac = annotate_expr(expr.cond, env, fn_name, record_calls)
            if ac.bt in (PS, D_LIST):
                raise BTAError(f"if condition cannot have binding time {ac.bt} in {fn_name}")
            at = annotate_expr(expr.then_branch, env, fn_name, record_calls)
            ae = annotate_expr(expr.else_branch, env, fn_name, record_calls)
            if ac.bt == S:
                res_bt = join_bt(at.bt, ae.bt, context=f"static if in {fn_name}")
                if res_bt == D:
                    at = _lift_if_needed(at, D, context=f"then-branch in {fn_name}")
                    ae = _lift_if_needed(ae, D, context=f"else-branch in {fn_name}")
                return AnnIf(ac, at, ae, res_bt)
            # Dynamic condition: both branches must be liftable to D scalars
            if at.bt not in (S, D) or ae.bt not in (S, D):
                raise BTAError(
                    f"dynamic if in {fn_name} cannot return static-only structure "
                    f"(branches have binding times {at.bt} and {ae.bt})"
                )
            at = _lift_if_needed(at, D, context=f"dynamic if then-branch in {fn_name}")
            ae = _lift_if_needed(ae, D, context=f"dynamic if else-branch in {fn_name}")
            return AnnIf(ac, at, ae, D)
        if isinstance(expr, Let):
            local = dict(env)
            ann_bindings = []
            for var, rhs in expr.bindings:
                arhs = annotate_expr(rhs, local, fn_name, record_calls)
                local[var] = arhs.bt
                ann_bindings.append((var, arhs))
            abody = annotate_expr(expr.body, local, fn_name, record_calls)
            return AnnLet(tuple(ann_bindings), abody, abody.bt)
        if isinstance(expr, Call):
            op = expr.op
            ann_args = [annotate_expr(a, env, fn_name, record_calls) for a in expr.args]
            if op in PRIMITIVES:
                for i, a in enumerate(ann_args):
                    if a.bt in (PS, D_LIST):
                        raise BTAError(
                            f"primitive '{op}' in {fn_name} cannot accept {a.bt} argument #{i}"
                        )
                if all(a.bt == S for a in ann_args):
                    return AnnPrim(op, tuple(ann_args), S)
                lifted = tuple(_lift_if_needed(a, D, context=f"primitive '{op}' in {fn_name}") for a in ann_args)
                return AnnPrim(op, lifted, D)
            if op == "length":
                if len(ann_args) != 1:
                    raise BTAError(f"length expects 1 argument in {fn_name}")
                a0 = ann_args[0]
                if a0.bt == D_LIST:
                    return AnnPrim("length", (a0,), D)
                if a0.bt in (S, PS):
                    return AnnPrim("length", (a0,), S)
                raise BTAError(f"length cannot be applied to dynamic scalar in {fn_name}")
            if op not in defs:
                raise BTAError(f"unknown function '{op}' called in {fn_name}")
            callee = defs[op]
            if len(ann_args) != callee.arity:
                raise BTAError(
                    f"call to '{op}' in {fn_name} has {len(ann_args)} args, expected {callee.arity}"
                )
            if record_calls:
                reachable.add(op)
                for i, a in enumerate(ann_args):
                    param_bts[op][i] = join_bt(
                        param_bts[op][i], a.bt, context=f"arg {i} of {op} called from {fn_name}"
                    )
            final_args = []
            for i, a in enumerate(ann_args):
                target = param_bts[op][i]
                if a.bt == S and target == D:
                    final_args.append(AnnLift(a, D))
                elif a.bt == S and target == PS:
                    final_args.append(_lift_static_list_to_ps(a))
                else:
                    final_args.append(a)
            return AnnCall(op, tuple(final_args), ret_bts[op])
        raise BTAError(f"unsupported AST node {expr!r}")

    # Fixed-point iteration
    for _ in range(128):
        prev_params = {k: tuple(v) for k, v in param_bts.items()}
        prev_rets = dict(ret_bts)
        prev_reach = set(reachable)

        for name in list(reachable):
            fn = defs[name]
            is_fold = (name == entry and fold_info is not None)
            p_bts = param_bts[name]
            for cl in fn.clauses:
                env: dict[str, str] = {}
                for i, (pat, bt) in enumerate(zip(cl.patterns, p_bts)):
                    _bind_pattern(
                        pat, bt, env, fn_name=name,
                        allow_d_list=(is_fold and i == fold_info.list_param),
                    )
                if cl.guard is not None:
                    ag = annotate_expr(cl.guard, env, name, record_calls=True)
                    if ag.bt != S:
                        raise BTAError(f"clause guard in {name} must be static (got {ag.bt})")
                abody = annotate_expr(cl.body, env, name, record_calls=True)
                ret_bts[name] = join_bt(ret_bts[name], abody.bt, context=f"return of {name}")

        if (
            {k: tuple(v) for k, v in param_bts.items()} == prev_params
            and ret_bts == prev_rets
            and reachable == prev_reach
        ):
            break
    else:
        raise BTAError("BTA fixed-point iteration did not converge")

    # Final annotation pass with converged binding times and explicit lifts
    ann_funcs: dict[str, AnnFunc] = {}
    for name in sorted(reachable):
        fn = defs[name]
        is_fold = (name == entry and fold_info is not None)
        p_bts = tuple(param_bts[name])
        r_bt = ret_bts[name]
        ann_clauses = []
        for cl in fn.clauses:
            env = {}
            for i, (pat, bt) in enumerate(zip(cl.patterns, p_bts)):
                _bind_pattern(
                    pat, bt, env, fn_name=name,
                    allow_d_list=(is_fold and i == fold_info.list_param),
                )
            aguard = annotate_expr(cl.guard, env, name, record_calls=False) if cl.guard is not None else None
            abody = annotate_expr(cl.body, env, name, record_calls=False)
            if abody.bt == S and r_bt == D:
                abody = AnnLift(abody, D)
            elif abody.bt == S and r_bt == PS:
                abody = _lift_static_list_to_ps(abody)
            ann_clauses.append(AnnClause(cl.patterns, p_bts, abody, aguard))
        ann_funcs[name] = AnnFunc(
            name=name,
            param_bts=p_bts,
            return_bt=r_bt,
            clauses=tuple(ann_clauses),
            fold_info=fold_info if is_fold else None,
        )

    return AnnotatedProgram(entry=entry, entry_division=entry_div, functions=ann_funcs)
