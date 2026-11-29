"""Unified Static C11 Library Target (`static-lib`).

Emits a standalone, zero-allocation C11 static library (`<name>.h`, `<name>.c`,
`lib<name>.a`) plus verified ownership receipts (`<name>.report.json` and
`report.json`) from a JSON pattern/entry profile.

Supports:
  - Pattern entries matching `experiments/patterns/profile.json` and `client.c`:
      * `{"handlers": [[threshold, answer], ...], "default": default}`
      * `{"sum": [["keep_ge" | "add", value], ...]}`
      * `{"match": [word | "?var" | "_", ...], "capture": "?var"}` (optional capture)
  - Generic normalized IR entries:
      * `{"ir": [...], "slots": N}` (optional `slots`)
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from scd import __version__ as SCD_VERSION
from scd.core.ir import BANK_LIMIT, analyze_banks, ir_stats, lower_c_body, normalize
from scd.core.report import build_report, verify_receipt, write_report
from specializer import specialize

ROOT = Path(__file__).resolve().parents[2]
PATTERNS_DIR = ROOT / "experiments" / "patterns"
IDENT = re.compile(r"[a-z][a-z0-9_]{0,47}")
UINT32_MAX = (1 << 32) - 1


@dataclass
class StaticLibArtifact:
    name: str
    directory: Path
    header: Path
    source: Path
    archive: Path
    report_path: Path
    report: dict
    programs: dict[str, list]
    bank_analysis: dict[int, dict]
    stats: dict


def _word(x) -> int:
    if type(x) is not int or not 0 <= x <= UINT32_MAX:
        raise ValueError(f"expected uint32 constant, received {x!r}")
    return x


def _sequence(value) -> list:
    if not isinstance(value, list) or len(value) > 32:
        raise ValueError("expected a list of at most 32 steps")
    return value


def encode_pattern(entry: dict) -> list:
    """Encode a JSON pattern entry into the static argument for `experiments/patterns/spec.shen`."""
    if not isinstance(entry, dict):
        raise ValueError("expected a pattern definition")
    keys = set(entry)
    if keys == {"handlers", "default"}:
        return [
            0,
            [[_word(k), _word(v)] for k, v in _sequence(entry["handlers"])],
            _word(entry["default"]),
        ]
    if keys == {"sum"}:
        ops = {"keep_ge": 0, "add": 1}
        steps = []
        for op, value in _sequence(entry["sum"]):
            if op not in ops:
                raise ValueError(f"unsupported sequence stage {op!r}")
            steps.append([ops[op], _word(value)])
        return [1, steps]
    if keys in ({"match"}, {"match", "capture"}):
        names: dict[str, int] = {}
        pattern = []
        for token in _sequence(entry["match"]):
            if token == "_":
                pattern.append([2])
            elif isinstance(token, str) and token.startswith("?") and IDENT.fullmatch(token[1:]):
                pattern.append([1, names.setdefault(token, len(names))])
            else:
                pattern.append([0, _word(token)])
        capture = entry.get("capture")
        if capture is not None and capture not in names:
            raise ValueError(f"capture {capture!r} has no binding")
        return [2, pattern, names.get(capture, -1)]
    raise ValueError(f"unknown pattern fields {sorted(entry)}")


def _merge_bank_analysis(merged: dict[int, dict], entry_banks: dict[int, dict]) -> None:
    """Conservatively merge per-entry bank analyses for the combined library report."""
    for bank_id, info in entry_banks.items():
        if bank_id not in merged:
            merged[bank_id] = dict(info)
            continue
        prev = merged[bank_id]
        if prev["mode"] == "full" or info["mode"] == "full":
            merged[bank_id] = {"mode": "full", "bound": None}
        elif prev["mode"] == "hwm" or info["mode"] == "hwm":
            merged[bank_id] = {"mode": "hwm", "bound": None}
        else:
            merged[bank_id] = {
                "mode": "static",
                "bound": max(prev["bound"] or 0, info["bound"] or 0),
            }


def _bank_reset_lines(banks: list[int], analysis: dict[int, dict]) -> list[str]:
    resets: list[str] = []
    for b in banks:
        info = analysis.get(b, {"mode": "full", "bound": None})
        mode = info["mode"]
        bound = info["bound"]
        if mode == "hwm":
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
    return resets


def build_static_lib(
    profile: Path | str | dict,
    out_dir: Path | str,
    *,
    name: str = "patterns",
    prefix: str = "pat_",
    patterns_dir: Path | None = None,
) -> StaticLibArtifact:
    """Compile a JSON pattern/IR profile into `<name>.h`, `<name>.c`, `lib<name>.a`, and receipts."""
    if not IDENT.fullmatch(name):
        raise ValueError(f"invalid library name {name!r}")

    out_path = Path(out_dir).resolve()
    out_path.mkdir(parents=True, exist_ok=True)

    if isinstance(profile, dict):
        profile_data = profile
        manifest_path = out_path / f"{name}.profile.json"
        manifest_path.write_text(
            json.dumps(profile_data, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    else:
        manifest_path = Path(profile).resolve()
        if not manifest_path.is_file():
            raise FileNotFoundError(f"profile not found: {manifest_path}")
        profile_data = json.loads(manifest_path.read_text(encoding="utf-8"))

    if not isinstance(profile_data, dict) or not profile_data:
        raise ValueError("expected a non-empty JSON object mapping entry names to definitions")

    pat_dir = Path(patterns_dir).resolve() if patterns_dir else PATTERNS_DIR
    used_pattern_spec = False

    prototypes: list[str] = []
    functions: list[str] = []
    programs: dict[str, list] = {}
    merged_banks: dict[int, dict] = {}
    all_bank_ids: set[int] = set()
    hwm_bank_ids: set[int] = set()
    entry_stats: dict[str, dict] = {}

    for entry_name, entry in profile_data.items():
        if not IDENT.fullmatch(entry_name):
            raise ValueError(f"invalid entry name {entry_name!r}")
        if not isinstance(entry, dict):
            raise ValueError(f"entry {entry_name!r} must be a JSON object")

        if "ir" in entry:
            raw_ir = entry["ir"]
            requested_slots = int(entry.get("slots", 1024))
            program = normalize(raw_ir, 0, (max(requested_slots, 1), 128))
            metrics = ir_stats(program, slots=max(requested_slots, 1))
            slot_count = max(metrics["slot_count"], 1)
            entry_banks = analyze_banks(program, slots=max(slot_count, requested_slots))
            lines, banks = lower_c_body(
                program,
                trap="return -1;",
                slots=max(slot_count, requested_slots),
                bank_analysis=entry_banks,
            )
        else:
            encoded = encode_pattern(entry)
            program = specialize("patterns", "shen", encoded, directory=pat_dir)
            used_pattern_spec = True
            metrics = ir_stats(program)
            slot_count = max(metrics["slot_count"], 1)
            entry_banks = analyze_banks(program)
            lines, banks = lower_c_body(
                program,
                trap="return -1;",
                bank_analysis=entry_banks,
            )

        _merge_bank_analysis(merged_banks, entry_banks)
        all_bank_ids.update(banks)
        for b in banks:
            if entry_banks.get(b, {}).get("mode") == "hwm":
                hwm_bank_ids.add(b)

        signature = f"int64_t {prefix}{entry_name}(const uint32_t *input, size_t length)"
        prototypes.append(signature + ";")
        resets = _bank_reset_lines(banks, entry_banks)
        functions.extend(
            [
                signature + " {",
                "    if (length > UINT32_MAX || (length && !input)) return -1;",
                "    int64_t count = (int64_t)length;",
                "    (void)count;",
                "    (void)input;",
                f"    int64_t slots[{slot_count}] = {{0}};",
                "    (void)slots;",
                *resets,
                *lines,
                "    return 0;",
                "}",
                "",
            ]
        )
        programs[entry_name] = program
        entry_stats[entry_name] = {
            "ir_nodes": metrics["node_count"],
            "slots": slot_count,
            "banks": banks,
        }

    guard = f"SCD_{name.upper()}_H"
    header_lines = [
        f"#ifndef {guard}",
        f"#define {guard}",
        "#include <stddef.h>",
        "#include <stdint.h>",
        *prototypes,
        "#endif",
    ]

    support_lines = [f'#include "{name}.h"']
    if all_bank_ids:
        support_lines.extend(
            [
                "#include <string.h>",
                f"enum {{ LIMIT = {BANK_LIMIT} }};",
                "static inline int64_t _scd_read_u32(const uint32_t *p, int64_t n, int64_t i) {",
                "    return i >= 0 && i < n ? (int64_t)p[i] : 0;",
                "}",
                "static inline int64_t _scd_read_i64(const int64_t *p, int64_t n, int64_t i) {",
                "    return i >= 0 && i < n ? p[i] : 0;",
                "}",
                "#define read_at(p, n, i) _Generic((p), \\",
                "    const uint32_t *: _scd_read_u32, \\",
                "    uint32_t *: _scd_read_u32, \\",
                "    default: _scd_read_i64)((p), (n), (i))",
                "static inline void write_at(int64_t *p, int64_t i, int64_t v) {",
                "    if (i >= 0 && i < LIMIT) p[i] = v;",
                "}",
            ]
        )
        for b in sorted(all_bank_ids):
            support_lines.append(f"static int64_t bank_{b}[LIMIT];")
            if b in hwm_bank_ids:
                support_lines.append(f"static int64_t bank_{b}_hwm = 0;")
    else:
        support_lines.extend(
            [
                "static inline int64_t read_at(const uint32_t *p, int64_t n, int64_t i) {",
                "    return i >= 0 && i < n ? (int64_t)p[i] : 0;",
                "}",
            ]
        )
    support_lines.append("#define emit(value) return (value)")
    support_lines.append("")

    header_path = out_path / f"{name}.h"
    source_path = out_path / f"{name}.c"
    archive_path = out_path / f"lib{name}.a"

    header_text = "\n".join(header_lines) + "\n"
    source_text = "\n".join(support_lines + functions) + "\n"

    header_path.write_text(header_text, encoding="utf-8")
    source_path.write_text(source_text, encoding="utf-8")

    with tempfile.TemporaryDirectory(dir=out_path) as tmp:
        obj_path = Path(tmp) / f"{name}.o"
        tmp_archive = Path(tmp) / f"lib{name}.a"
        clang = os.environ.get("CLANG", "clang")
        ar = os.environ.get("AR", "ar")
        subprocess.run(
            [
                clang,
                "-std=c11",
                "-O2",
                "-Wall",
                "-Wextra",
                "-Wno-unused-function",
                "-Werror",
                "-c",
                str(source_path),
                "-o",
                str(obj_path),
            ],
            check=True,
            timeout=60,
        )
        subprocess.run(
            [ar, "rcs", str(tmp_archive), str(obj_path)],
            check=True,
            timeout=60,
        )
        os.replace(tmp_archive, archive_path)

    combined_ir = ["seq", *programs.values()]
    total_slots = max((s["slots"] for s in entry_stats.values()), default=0)
    stats = {
        "target": "static-lib",
        "library": archive_path.name,
        "header": header_path.name,
        "entries": entry_stats,
        "slots": total_slots,
        "blocks": len(programs),
        "archive_bytes": archive_path.stat().st_size,
        "c_lines": source_text.count("\n"),
    }

    source_paths: list[Path] = []
    if used_pattern_spec:
        source_paths.append(pat_dir / "spec.shen")
    source_paths.extend([header_path, source_path, archive_path])

    report = build_report(
        manifest_path,
        source_paths,
        combined_ir,
        stats,
        compiler_version=f"scd/{SCD_VERSION}",
        schema_version="static-lib-profile/1",
        capabilities=["static-lib", "c11", "zero-alloc"],
        bank_analysis=merged_banks,
        wasm_path=None,
        base_dir=out_path,
    )
    verify_receipt(report, out_path)

    named_report_path = out_path / f"{name}.report.json"
    write_report(report, named_report_path)
    write_report(report, out_path / "report.json")

    return StaticLibArtifact(
        name=name,
        directory=out_path,
        header=header_path,
        source=source_path,
        archive=archive_path,
        report_path=named_report_path,
        report=report,
        programs=programs,
        bank_analysis=merged_banks,
        stats=stats,
    )


compile_library = build_static_lib

__all__ = [
    "PATTERNS_DIR",
    "StaticLibArtifact",
    "build_static_lib",
    "compile_library",
    "encode_pattern",
]
