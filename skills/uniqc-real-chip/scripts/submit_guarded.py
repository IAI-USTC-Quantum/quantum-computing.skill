#!/usr/bin/env python3
"""Guarded, idempotent OriginQ native-batch submitter via lightweight UniQC OriginQAdapter.

Safety invariants:
  1. Default mode is DRY-RUN ONLY (zero cloud submission, prints cost summary).
  2. Real cloud submission requires explicit `--execute` AND an `approval.json`
     matching `sha256(job.json)` (unless `--kind screen`).
  3. Refuses to resubmit any batch that already has `attempt` or `id.json`.
  4. Validates every qubit against `live.json`, every CZ edge against live + eligible
     edges, and passes every OriginIR string through `OriginQAdapter.dry_run(...)`.
  5. Always disables cloud auto_mapping, circuit_optimize, and measurement_amend.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from light_loader import (
    atomic_write_json,
    create_exclusive,
    load_originq_adapter,
    now_iso,
    ops_to_originir,
    sha256_bytes,
    sha256_file,
)


def mint_approval(
    batch_dir: Path,
    *,
    eligible_edges: list[list[int]] | None = None,
    note: str = "Explicit user approval",
) -> dict[str, Any]:
    job_path = batch_dir / "job.json"
    if not job_path.is_file():
        raise FileNotFoundError(f"Missing {job_path}")
    job = json.loads(job_path.read_text(encoding="utf-8"))
    payload: dict[str, Any] = {
        "approved_at": now_iso(),
        "chip": job["chip"],
        "sha": sha256_file(job_path),
        "n_circuits": len(job["circuits"]),
        "shots": int(job["shots"]),
        "total_shots": len(job["circuits"]) * int(job["shots"]),
        "note": note,
    }
    if eligible_edges is not None:
        payload["eligible"] = [sorted([int(u), int(v)]) for u, v in eligible_edges]
    atomic_write_json(batch_dir / "approval.json", payload, indent=1)
    print(f"[approved] {batch_dir}/approval.json -> {payload['n_circuits']} circuits x {payload['shots']} shots = {payload['total_shots']:,}")
    return payload


def validate_and_submit(
    batch_dir: Path,
    *,
    live_path: Path,
    kind: str = "experiment",
    execute: bool = False,
    skip_adapter_dry_run: bool = False,
    max_shots: int = 8192,
) -> dict[str, Any]:
    batch_dir = batch_dir.resolve()
    job_path = batch_dir / "job.json"
    if not job_path.is_file():
        raise FileNotFoundError(f"Missing {job_path}")

    job = json.loads(job_path.read_text(encoding="utf-8"))
    chip = job["chip"]
    shots = int(job["shots"])
    circs = job["circuits"]
    if not (1 <= len(circs) <= 200):
        raise ValueError(f"Batch circuit count {len(circs)} outside [1, 200]. Split into <=200-circuit batches.")
    if not (100 <= shots <= max_shots):
        raise ValueError(f"shots={shots} outside [100, {max_shots}].")

    live = json.loads(live_path.read_text(encoding="utf-8"))
    if live["chip"] != chip:
        raise ValueError(f"Chip mismatch: job={chip} vs live={live['chip']}")
    live_nodes = set(int(q) for q in live["nodes"])
    edges = {tuple(sorted((int(u), int(v)))) for u, v in live["edges"]}

    job_sha = sha256_file(job_path)
    if kind == "experiment":
        appr_path = batch_dir / "approval.json"
        if not appr_path.is_file():
            raise RuntimeError(
                f"Missing {appr_path}. Review the dry-run cost summary and create approval.json first."
            )
        appr = json.loads(appr_path.read_text(encoding="utf-8"))
        if appr.get("sha") != job_sha:
            raise RuntimeError(f"approval.json hash mismatch: {appr.get('sha')} != {job_sha}")
        if "eligible" in appr:
            edges &= {tuple(sorted((int(u), int(v)))) for u, v in appr["eligible"]}

    ir_lines: list[str] = []
    max_w = 0
    max_cz = 0
    for idx, c in enumerate(circs):
        q = [int(x) for x in c["phys"]]
        if len(q) != len(set(q)) or not (set(q) <= live_nodes):
            raise ValueError(f"Circuit {idx} uses unavailable or duplicate qubits: {q}")
        cz_cnt = 0
        for op in c["ops"]:
            if op[0] == "cz":
                cz_cnt += 1
                e = tuple(sorted((q[int(op[1])], q[int(op[2])])))
                if e not in edges:
                    raise ValueError(f"Circuit {idx} uses disallowed/inactive edge {e}")
        max_w = max(max_w, len(q))
        max_cz = max(max_cz, cz_cnt)
        ir_lines.append(ops_to_originir(q, c["ops"]))

    summary = {
        "batch": batch_dir.name,
        "chip": chip,
        "kind": kind,
        "n_circuits": len(ir_lines),
        "shots": shots,
        "total_shots": len(ir_lines) * shots,
        "max_width": max_w,
        "max_cz": max_cz,
        "job_sha256": job_sha,
        "executed": False,
    }

    adapter = None
    if not skip_adapter_dry_run:
        adapter = load_originq_adapter()
        max_batch = min(200, getattr(adapter, "max_native_batch_size", 200))
        if len(ir_lines) > max_batch:
            raise ValueError(f"Batch size {len(ir_lines)} exceeds adapter limit {max_batch}")
        for idx, ir_str in enumerate(ir_lines):
            res = adapter.dry_run(ir_str, backend_name=chip, shots=shots)
            if not res.success:
                raise RuntimeError(f"OriginQAdapter dry_run failed on circuit {idx}: {getattr(res, 'details', res)}")

    if not execute:
        print(
            f"[dry-run ok] {batch_dir.name} on {chip}: {summary['n_circuits']} circuits x "
            f"{shots} shots = {summary['total_shots']:,} total shots "
            f"(max_w={max_w}, max_cz={max_cz}). Pass --execute to submit."
        )
        return summary

    # Hard non-resubmission guard
    if (batch_dir / "attempt").exists() or (batch_dir / "id.json").exists():
        raise FileExistsError(
            f"Refusing to resubmit {batch_dir}: `attempt` or `id.json` already exists."
        )

    if adapter is None:
        adapter = load_originq_adapter()

    full_ir = "\n".join(ir_lines)
    opts = {
        "backend_name": chip,
        "shots": shots,
        "native_batch": True,
        "auto_mapping": False,
        "circuit_optimize": False,
        "measurement_amend": False,
    }
    create_exclusive(batch_dir / "submitted.ir", full_ir)
    create_exclusive(
        batch_dir / "attempt",
        {
            "at": now_iso(),
            "api": "uniqc.OriginQAdapter.submit_batch",
            "options": opts,
            "n": len(ir_lines),
            "sha256": sha256_bytes(full_ir.encode("utf-8")),
            "job_hash": job_sha,
        },
    )

    try:
        ids = adapter.submit_batch(ir_lines, **opts)
    except Exception as exc:
        msg = str(exc).lower()
        cat = next(
            (
                t
                for t in [
                    "resource is null",
                    "unavailable",
                    "insufficient",
                    "exceed",
                    "limit",
                    "timeout",
                    "busy",
                    "invalid",
                    "failed",
                ]
                if t in msg
            ),
            "unknown",
        )
        create_exclusive(
            batch_dir / "submission_error.json",
            {"at": now_iso(), "type": type(exc).__name__, "category": cat},
        )
        print(f"[refused] {batch_dir.name}: {type(exc).__name__} ({cat})")
        summary["error_category"] = cat
        return summary

    if not ids or len(ids) != 1 or not ids[0]:
        raise RuntimeError(f"Unexpected task id return from submit_batch: {ids!r}")

    create_exclusive(
        batch_dir / "id.json",
        {"id": ids[0], "submitted": now_iso(), "n": len(ir_lines), "shots": shots, "chip": chip},
    )
    summary["executed"] = True
    print(f"[submitted] {batch_dir.name} on {chip}: {len(ir_lines)} circuits x {shots} shots accepted (id recorded in id.json)")
    return summary


def main() -> None:
    ap = argparse.ArgumentParser(description="Guarded OriginQ native-batch submitter (dry-run by default).")
    ap.add_argument("batch_dir", type=Path, help="Batch directory containing job.json")
    ap.add_argument("--live", type=Path, required=True, help="Path to live.json")
    ap.add_argument("--kind", choices=["screen", "experiment"], default="experiment")
    ap.add_argument("--approve", action="store_true", help="Mint approval.json bound to current job.json")
    ap.add_argument("--note", default="Explicit user approval", help="Note recorded in approval.json")
    ap.add_argument("--execute", action="store_true", help="Actually submit to OriginQ cloud (irreversible)")
    ap.add_argument("--skip-adapter-dry-run", action="store_true", help="Offline syntax/edge validation only")
    args = ap.parse_args()

    if args.approve:
        mint_approval(args.batch_dir, note=args.note)
        if not args.execute:
            return
    validate_and_submit(
        args.batch_dir,
        live_path=args.live,
        kind=args.kind,
        execute=args.execute,
        skip_adapter_dry_run=args.skip_adapter_dry_run,
    )


if __name__ == "__main__":
    main()
