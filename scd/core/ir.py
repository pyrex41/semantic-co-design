"""Normalized structured IR with live scratch-bounds inference and C11 lowering.

Extends `specializer/backend.py` so each scratch bank is reset minimally:
  - "static": every write index is statically bounded to [0, bound - 1];
              emit `memset(bank_b, 0, bound * sizeof(int64_t))` (or omit when bound == 0).
  - "hwm":    indices are not statically bounded; maintain a per-bank dynamic
              high-water mark `bank_b_hwm` and clear only `0 .. bank_b_hwm - 1`.
  - "full":   fallback unconditional `memset(bank_b, 0, sizeof bank_b)` (only when
              `allow_hwm=False` or `force_full=True`).
"""

from pathlib import Path

from specializer.backend import (
    ARITHMETIC,
    EXPRESSIONS,
    LIMITS,
    STATEMENTS,
    expression,
    integer,
    node,
    normalize,
    slot,
)

BANK_LIMIT = 65536
DEFAULT_TEMPLATE = Path(__file__).resolve().parents[2] / "specializer" / "driver.c.in"


def _assigned_slots(tree, out):
    """Collect all scalar slots assigned anywhere inside statement `tree`."""
    op = tree[0]
    if op == "set":
        out.add(tree[1])
    elif op == "seq":
        for child in tree[1:]:
            _assigned_slots(child, out)
    elif op == "if":
        _assigned_slots(tree[2], out)
        _assigned_slots(tree[3], out)
    elif op == "while":
        _assigned_slots(tree[2], out)


def _expr_upper_bound(tree, env):
    """Return a sound inclusive upper bound for `tree`, or None if unbounded."""
    if type(tree) is int:
        return tree
    op = tree[0]
    if op == "var":
        return env.get(tree[1])
    if op == "mod":
        modulus = tree[2]
        if type(modulus) is int and modulus > 0:
            # In C/IR truncated remainder, a % m <= m - 1 for all integers a.
            return modulus - 1
        return None
    if op == "add":
        a = _expr_upper_bound(tree[1], env)
        b = _expr_upper_bound(tree[2], env)
        if a is not None and b is not None:
            return a + b
        return None
    if op == "sub":
        a = _expr_upper_bound(tree[1], env)
        b = tree[2]
        if a is not None and type(b) is int:
            return a - b
        return None
    if op == "mul":
        a, b = tree[1], tree[2]
        if type(a) is int and a >= 0:
            ub = _expr_upper_bound(b, env)
            return None if ub is None else a * ub
        if type(b) is int and b >= 0:
            ub = _expr_upper_bound(a, env)
            return None if ub is None else ub * b
        return None
    if op == "div":
        b = tree[2]
        if type(b) is int and b > 0:
            ub = _expr_upper_bound(tree[1], env)
            if ub is not None:
                return ub // b if ub >= 0 else 0
        return None
    if op == "u32":
        ub = _expr_upper_bound(tree[1], env)
        if ub is not None and ub >= 0:
            return min(ub, (1 << 32) - 1)
        return (1 << 32) - 1
    return None


def _refine_env(cond, truth, env):
    """Return a copy of `env` refined by assuming `cond` evaluates to `truth`."""
    refined = dict(env)
    if type(cond) is int or not isinstance(cond, list):
        return refined
    op = cond[0]
    if op == "and" and truth:
        refined = _refine_env(cond[1], True, refined)
        refined = _refine_env(cond[2], True, refined)
        return refined
    if op == "or" and not truth:
        refined = _refine_env(cond[1], False, refined)
        refined = _refine_env(cond[2], False, refined)
        return refined

    def tighten(slot_id, ub):
        prev = refined.get(slot_id)
        refined[slot_id] = ub if prev is None else min(prev, ub)

    if op in ("lt", "le", "eq"):
        lhs, rhs = cond[1], cond[2]
        if truth:
            # var < K  => var <= K - 1;  var <= K => var <= K;  var == K => var <= K
            if isinstance(lhs, list) and lhs[0] == "var":
                rhs_ub = _expr_upper_bound(rhs, refined)
                if rhs_ub is not None:
                    tighten(lhs[1], rhs_ub - 1 if op == "lt" else rhs_ub)
            if op == "eq" and isinstance(rhs, list) and rhs[0] == "var":
                lhs_ub = _expr_upper_bound(lhs, refined)
                if lhs_ub is not None:
                    tighten(rhs[1], lhs_ub)
        else:
            # !(K < var)  => var <= K;  !(K <= var) => var <= K - 1
            if op in ("lt", "le") and isinstance(rhs, list) and rhs[0] == "var":
                lhs_ub = _expr_upper_bound(lhs, refined)
                if lhs_ub is not None:
                    tighten(rhs[1], lhs_ub if op == "lt" else lhs_ub - 1)
    return refined


def _merge_env(env_a, env_b):
    """Conservative join of two upper-bound environments."""
    merged = {}
    for k, va in env_a.items():
        if k in env_b:
            merged[k] = max(va, env_b[k])
    return merged


def _collect_expr_banks(tree, read_banks):
    """Record every bank referenced by a `get` inside expression `tree`."""
    if type(tree) is int:
        return
    op = tree[0]
    if op == "get":
        read_banks.add(tree[1])
        _collect_expr_banks(tree[2], read_banks)
    else:
        for child in tree[1:]:
            _collect_expr_banks(child, read_banks)


def analyze_banks(program, *, slots=1024, depth=128, allow_hwm=True, force_full=False):
    """Analyze every scratch bank accessed by a normalized IR program.

    Returns `{bank_id: {"mode": "static"|"hwm"|"full", "bound": int|None}}`,
    where `bound` (for `"static"` mode) is the exclusive upper bound on written
    indices (i.e. number of `int64_t` elements to zero: `0 .. bound - 1`).
    """
    program = normalize(program, 0, (slots, depth))
    read_banks = set()
    # bank_id -> exclusive static bound (int), or None if an unbounded write exists
    write_bounds = {}

    def record_write(bank_id, idx_expr, env):
        ub = _expr_upper_bound(idx_expr, env)
        if ub is None or ub + 1 >= BANK_LIMIT:
            write_bounds[bank_id] = None
            return
        needed = 0 if ub < 0 else ub + 1
        if bank_id not in write_bounds:
            write_bounds[bank_id] = needed
        elif write_bounds[bank_id] is not None:
            write_bounds[bank_id] = max(write_bounds[bank_id], needed)

    def walk(stmt, env):
        op = stmt[0]
        if op == "seq":
            cur = env
            for child in stmt[1:]:
                cur = walk(child, cur)
            return cur
        if op == "trap":
            return env
        if op == "emit":
            _collect_expr_banks(stmt[1], read_banks)
            return env
        if op == "set":
            _collect_expr_banks(stmt[2], read_banks)
            nxt = dict(env)
            ub = _expr_upper_bound(stmt[2], env)
            if ub is None:
                nxt.pop(stmt[1], None)
            else:
                nxt[stmt[1]] = ub
            return nxt
        if op == "put":
            _collect_expr_banks(stmt[2], read_banks)
            _collect_expr_banks(stmt[3], read_banks)
            record_write(stmt[1], stmt[2], env)
            return env
        if op == "if":
            _collect_expr_banks(stmt[1], read_banks)
            t_env = walk(stmt[2], _refine_env(stmt[1], True, env))
            e_env = walk(stmt[3], _refine_env(stmt[1], False, env))
            return _merge_env(t_env, e_env)
        if op == "while":
            _collect_expr_banks(stmt[1], read_banks)
            modified = set()
            _assigned_slots(stmt[2], modified)
            loop_entry = {k: v for k, v in env.items() if k not in modified}
            body_env = _refine_env(stmt[1], True, loop_entry)
            walk(stmt[2], body_env)
            return _refine_env(stmt[1], False, loop_entry)
        raise ValueError(f"unexpected IR statement: {op}")

    # At entry to evaluate(), all scalar slots are zero-initialized.
    # Only slots that are read before assignment benefit; track them lazily via
    # modified-set invalidation, initializing all referenced slots to 0.
    initial_env = {}
    all_slots = set()
    _collect_all_slots(program, all_slots)
    for s in all_slots:
        initial_env[s] = 0

    walk(program, initial_env)

    all_banks = sorted(read_banks | set(write_bounds))
    result = {}
    for b in all_banks:
        if force_full:
            result[b] = {"mode": "full", "bound": None}
            continue
        if b not in write_bounds:
            # Read-only bank: zero-initialized at startup, never dirtied.
            result[b] = {"mode": "static", "bound": 0}
        elif write_bounds[b] is not None:
            result[b] = {"mode": "static", "bound": write_bounds[b]}
        elif allow_hwm:
            result[b] = {"mode": "hwm", "bound": None}
        else:
            result[b] = {"mode": "full", "bound": None}
    return result


def _collect_all_slots(tree, out):
    """Collect every scalar slot referenced in statements or expressions."""
    if type(tree) is int:
        return
    op = tree[0]
    if op in ("var", "set"):
        out.add(tree[1])
        for child in tree[2:]:
            _collect_all_slots(child, out)
    elif op in ("get", "put"):
        for child in tree[2:]:
            _collect_all_slots(child, out)
    else:
        for child in tree[1:]:
            _collect_all_slots(child, out)


def ir_stats(program, *, slots=1024, depth=128):
    """Compute structural metrics for a normalized IR program."""
    program = normalize(program, 0, (slots, depth))
    counts = {"nodes": 0, "statements": 0, "expressions": 0}
    used_slots = set()
    used_banks = set()

    def walk_expr(e):
        counts["nodes"] += 1
        counts["expressions"] += 1
        if type(e) is int:
            return
        op = e[0]
        if op == "var":
            used_slots.add(e[1])
        elif op == "get":
            used_banks.add(e[1])
            walk_expr(e[2])
        else:
            for c in e[1:]:
                walk_expr(c)

    def walk_stmt(s):
        counts["nodes"] += 1
        counts["statements"] += 1
        op = s[0]
        if op == "seq":
            for c in s[1:]:
                walk_stmt(c)
        elif op == "trap":
            pass
        elif op == "emit":
            walk_expr(s[1])
        elif op == "set":
            used_slots.add(s[1])
            walk_expr(s[2])
        elif op == "put":
            used_banks.add(s[1])
            walk_expr(s[2])
            walk_expr(s[3])
        elif op == "if":
            walk_expr(s[1])
            walk_stmt(s[2])
            walk_stmt(s[3])
        elif op == "while":
            walk_expr(s[1])
            walk_stmt(s[2])

    walk_stmt(program)
    max_slot = max(used_slots) if used_slots else -1
    return {
        "node_count": counts["nodes"],
        "statement_count": counts["statements"],
        "expression_count": counts["expressions"],
        "slots_used": len(used_slots),
        "max_slot": max_slot,
        "slot_count": max_slot + 1 if used_slots else 0,
        "banks": sorted(used_banks),
    }


def lower_c_body(
    program,
    *,
    trap="exit(2);",
    slots=1024,
    depth=128,
    checked=False,
    bank_analysis=None,
    allow_hwm=True,
    force_full=False,
):
    """Return C statements and sorted scratch bank IDs for `program`.

    When a bank's analysis mode is `"hwm"`, every `put` updates `bank_{b}_hwm`
    after `write_at` succeeds so the next invocation clears only `0 .. hwm - 1`.
    """
    program = normalize(program, 0, (slots, depth))
    if bank_analysis is None:
        bank_analysis = analyze_banks(
            program, slots=slots, depth=depth, allow_hwm=allow_hwm, force_full=force_full
        )
    banks = set()

    def c_expr(tree):
        if type(tree) is int:
            return "INT64_MIN" if tree == -(2**63) else f"INT64_C({tree})"
        op, *args = tree
        if op == "len":
            return "count"
        if op == "var":
            return f"slots[{args[0]}]"
        if op == "at":
            return f"read_at(input, count, {c_expr(args[0])})"
        if op == "get":
            banks.add(args[0])
            return f"read_at(bank_{args[0]}, LIMIT, {c_expr(args[1])})"
        if op == "u32":
            return f"((int64_t)(uint32_t){c_expr(args[0])})"
        if checked and op in ("add", "sub", "mul", "div", "mod"):
            return f"op_{op}({c_expr(args[0])}, {c_expr(args[1])})"
        sign = ARITHMETIC[op][0] if op in ARITHMETIC else {"div": "/", "mod": "%"}[op]
        return f"({c_expr(args[0])} {sign} {c_expr(args[1])})"

    lines = []

    def statement(tree, level):
        op, *args = tree

        def line(code):
            lines.append("    " * level + code)

        if op == "seq":
            for child in args:
                statement(child, level)
        elif op == "trap":
            line(trap)
        elif op == "emit":
            line(f"emit({c_expr(args[0])});")
        elif op == "set":
            line(f"slots[{args[0]}] = {c_expr(args[1])};")
        elif op == "put":
            bank_id = args[0]
            banks.add(bank_id)
            mode = bank_analysis.get(bank_id, {}).get("mode", "full")
            if mode == "hwm":
                idx_c = c_expr(args[1])
                val_c = c_expr(args[2])
                line("{")
                lines.append("    " * (level + 1) + f"int64_t _scd_idx = {idx_c};")
                lines.append("    " * (level + 1) + f"write_at(bank_{bank_id}, _scd_idx, {val_c});")
                lines.append(
                    "    " * (level + 1)
                    + f"if (_scd_idx >= bank_{bank_id}_hwm) bank_{bank_id}_hwm = _scd_idx + 1;"
                )
                line("}")
            else:
                line(f"write_at(bank_{bank_id}, {c_expr(args[1])}, {c_expr(args[2])});")
        else:
            cond = c_expr(args[0])
            line(f"{op} ({cond} != 0) {{")
            statement(args[1], level + 1)
            if op == "if" and args[2] != ["seq"]:
                line("} else {")
                statement(args[2], level + 1)
            line("}")

    statement(program, 1)
    return lines, sorted(banks)


def generate(
    program,
    *,
    template=None,
    slots=1024,
    depth=128,
    checked=False,
    allow_hwm=True,
    force_full=False,
):
    """Lower normalized IR to C11 with minimal, exact scratch-bank resets."""
    program = normalize(program, 0, (slots, depth))
    analysis = analyze_banks(
        program, slots=slots, depth=depth, allow_hwm=allow_hwm, force_full=force_full
    )
    lines, banks = lower_c_body(
        program,
        trap="exit(2);" if template is None else "TRAP();",
        slots=slots,
        depth=depth,
        checked=checked,
        bank_analysis=analysis,
        allow_hwm=allow_hwm,
        force_full=force_full,
    )

    declarations = []
    resets = []
    for b in banks:
        info = analysis.get(b, {"mode": "full", "bound": None})
        mode = info["mode"]
        bound = info["bound"]
        declarations.append(f"static int64_t bank_{b}[LIMIT];")
        if mode == "hwm":
            declarations.append(f"static int64_t bank_{b}_hwm = 0;")
            resets.append(f"    if (bank_{b}_hwm > 0) {{")
            resets.append(
                f"        memset(bank_{b}, 0, (size_t)bank_{b}_hwm * sizeof(int64_t));"
            )
            resets.append(f"        bank_{b}_hwm = 0;")
            resets.append("    }")
        elif mode == "static":
            if bound and bound > 0:
                resets.append(
                    f"    memset(bank_{b}, 0, (size_t){bound} * sizeof(int64_t));"
                )
        else:
            resets.append(f"    memset(bank_{b}, 0, sizeof bank_{b});")

    if template is None:
        template = DEFAULT_TEMPLATE.read_text()
    return (
        template.replace("/* SLOTS */", str(slots))
        .replace("/* BANKS */", "\n".join(declarations))
        .replace("/* PROGRAM */", "\n".join(resets + lines))
    )


__all__ = [
    "ARITHMETIC",
    "BANK_LIMIT",
    "DEFAULT_TEMPLATE",
    "EXPRESSIONS",
    "LIMITS",
    "STATEMENTS",
    "analyze_banks",
    "expression",
    "generate",
    "integer",
    "ir_stats",
    "lower_c_body",
    "node",
    "normalize",
    "slot",
]
