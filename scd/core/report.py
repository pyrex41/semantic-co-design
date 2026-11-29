"""Specialization Report & Ownership Receipt (`scd-report/1`).

Emits a deterministic JSON report recording:
  - IR metrics (node count, statement/expression counts, slot count, block count)
  - Per-bank scratch-bounds analysis
  - Specialization / widening metadata (static vs. dynamic params, widened points)
  - Cryptographic ownership receipt: SHA-256 digests and byte sizes of the
    manifest, every source file, optional WASM artifact, and a canonical
    receipt digest over the report payload.

`verify_receipt(report, base_dir)` re-hashes every recorded file and raises
`ReceiptVerificationError` on any missing file, size mismatch, or digest tamper.
"""

import hashlib
import json
import os
from pathlib import Path

from scd.core.ir import ir_stats

REPORT_FORMAT = "scd-report/1"


class ReceiptVerificationError(ValueError):
    """Raised when an ownership receipt fails integrity verification."""


def sha256_bytes(data: bytes) -> str:
    """Return lowercase hex SHA-256 digest of `data`."""
    return hashlib.sha256(data).hexdigest()


def sha256_file(path) -> str:
    """Return lowercase hex SHA-256 digest of file at `path`."""
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _canonical_json(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _record_path(path: Path, anchor: Path | None) -> str:
    """Format `path` relative to `anchor` when possible, using POSIX separators."""
    if anchor is not None:
        try:
            rel = path.resolve().relative_to(anchor.resolve())
            return rel.as_posix()
        except ValueError:
            return Path(os.path.relpath(path.resolve(), anchor.resolve())).as_posix()
    return path.as_posix()


def _hash_entry(path, anchor: Path | None) -> dict:
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"cannot hash missing file: {p}")
    return {
        "path": _record_path(p, anchor),
        "sha256": sha256_file(p),
        "bytes": p.stat().st_size,
    }


def _compute_receipt_digest(report: dict) -> str:
    """Compute canonical SHA-256 over the report excluding `receipt.receipt_sha256`."""
    receipt = dict(report["receipt"])
    receipt.pop("receipt_sha256", None)
    payload = {
        "format": report["format"],
        "compiler_version": report["compiler_version"],
        "schema_version": report["schema_version"],
        "capabilities": report["capabilities"],
        "ir": report["ir"],
        "specialization": report["specialization"],
        "artifacts": report["artifacts"],
        "receipt": receipt,
    }
    return sha256_bytes(_canonical_json(payload))


def build_report(
    manifest_path,
    source_paths,
    ir_tree,
    stats,
    *,
    compiler_version,
    schema_version,
    capabilities,
    bank_analysis,
    wasm_path=None,
    base_dir=None,
) -> dict:
    """Build a structured specialization report & ownership receipt dict."""
    manifest_p = Path(manifest_path)
    if base_dir is not None:
        anchor = Path(base_dir)
    elif manifest_p.is_absolute():
        anchor = manifest_p.parent
    else:
        anchor = None

    stats = dict(stats) if stats is not None else {}
    metrics = ir_stats(ir_tree)

    slot_count = stats.get("slots", stats.get("slot_count", metrics["slot_count"]))
    block_count = stats.get("blocks", stats.get("block_count", 1))

    norm_banks = {
        str(k): {"mode": v["mode"], "bound": v["bound"]}
        for k, v in sorted(bank_analysis.items(), key=lambda kv: int(kv[0]))
    }

    manifest_entry = _hash_entry(manifest_p, anchor)
    source_entries = [_hash_entry(sp, anchor) for sp in source_paths]
    wasm_entry = _hash_entry(wasm_path, anchor) if wasm_path is not None else None

    specialization = {
        "static_params": stats.get("static_params", []),
        "dynamic_params": stats.get("dynamic_params", []),
        "specialized": stats.get("specialized", []),
        "widened": stats.get("widened", []),
    }
    extra_keys = {
        k: v
        for k, v in stats.items()
        if k
        not in (
            "slots",
            "slot_count",
            "blocks",
            "block_count",
            "static_params",
            "dynamic_params",
            "specialized",
            "widened",
        )
    }
    if extra_keys:
        specialization["extra"] = extra_keys

    report = {
        "format": REPORT_FORMAT,
        "compiler_version": str(compiler_version),
        "schema_version": str(schema_version),
        "capabilities": list(capabilities),
        "ir": {
            "node_count": metrics["node_count"],
            "statement_count": metrics["statement_count"],
            "expression_count": metrics["expression_count"],
            "slot_count": int(slot_count),
            "block_count": int(block_count),
            "ir_sha256": sha256_bytes(_canonical_json(ir_tree)),
            "banks": norm_banks,
        },
        "specialization": specialization,
        "artifacts": {
            "wasm_bytes": wasm_entry["bytes"] if wasm_entry is not None else None,
        },
        "receipt": {
            "manifest": manifest_entry,
            "sources": source_entries,
            "wasm": wasm_entry,
        },
    }
    report["receipt"]["receipt_sha256"] = _compute_receipt_digest(report)
    return report


def _verify_entry(entry: dict, base: Path, label: str) -> None:
    if not isinstance(entry, dict) or "path" not in entry or "sha256" not in entry:
        raise ReceiptVerificationError(f"malformed receipt entry for {label}")
    rel = entry["path"]
    target = base / rel
    if not target.is_file():
        raise ReceiptVerificationError(f"missing {label} file: {target}")
    actual_size = target.stat().st_size
    expected_size = entry.get("bytes")
    if expected_size is not None and actual_size != expected_size:
        raise ReceiptVerificationError(
            f"size mismatch for {label} ({rel}): expected {expected_size}, got {actual_size}"
        )
    actual_hash = sha256_file(target)
    if actual_hash != entry["sha256"]:
        raise ReceiptVerificationError(
            f"SHA-256 mismatch for {label} ({rel}): expected {entry['sha256']}, got {actual_hash}"
        )


def verify_receipt(report: dict, base_dir) -> bool:
    """Re-hash manifest, all sources, and optional WASM artifact; raise on any tamper."""
    if not isinstance(report, dict) or report.get("format") != REPORT_FORMAT:
        raise ReceiptVerificationError(
            f"unsupported report format: {report.get('format') if isinstance(report, dict) else type(report).__name__}"
        )
    receipt = report.get("receipt")
    if not isinstance(receipt, dict):
        raise ReceiptVerificationError("report missing receipt section")

    recorded_digest = receipt.get("receipt_sha256")
    if not recorded_digest:
        raise ReceiptVerificationError("receipt missing receipt_sha256")
    expected_digest = _compute_receipt_digest(report)
    if recorded_digest != expected_digest:
        raise ReceiptVerificationError(
            f"receipt metadata tampered: expected {expected_digest}, got {recorded_digest}"
        )

    base = Path(base_dir)
    _verify_entry(receipt.get("manifest"), base, "manifest")

    sources = receipt.get("sources")
    if not isinstance(sources, list):
        raise ReceiptVerificationError("receipt sources must be a list")
    for idx, src in enumerate(sources):
        _verify_entry(src, base, f"source[{idx}]")

    wasm = receipt.get("wasm")
    if wasm is not None:
        _verify_entry(wasm, base, "wasm")

    return True


def write_report(report: dict, path) -> Path:
    """Write `report` as deterministic formatted JSON to `path`."""
    p = Path(path)
    p.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return p


def load_report(path) -> dict:
    """Load a report JSON file from `path`."""
    return json.loads(Path(path).read_text(encoding="utf-8"))


__all__ = [
    "REPORT_FORMAT",
    "ReceiptVerificationError",
    "build_report",
    "load_report",
    "sha256_bytes",
    "sha256_file",
    "verify_receipt",
    "write_report",
]
