#!/usr/bin/env python3
"""Read-only, offline-resilient result retriever & 3-way verifier for OriginQ batches.

Never submits, resubmits, or cancels cloud tasks.
Archives:
  - probCount.json.gz (raw cloud hex payload)
  - raw.json.gz       (pyqpanda3 SDK decoded counts)
  - counts.json.gz    (normalized fixed-width LSB-rightmost binary counts)
Asserts exact 3-way equality and exact shots count before writing `finish`.
Optionally cross-checks counts independently via UniQC OriginQAdapter.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import time
from collections import Counter
from pathlib import Path
from typing import Any

from light_loader import (
    atomic_write_json,
    init_originq_service,
    load_originq_adapter,
    now_iso,
    sha256_file,
)


def _atomic_write_gz(path: Path, obj: Any) -> None:
    data = json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    blob = gzip.compress(data, compresslevel=4, mtime=0)
    tmp = path.with_name(path.name + ".partial")
    with tmp.open("wb") as f:
        f.write(blob)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def normalize_counts(items, width: int) -> dict[str, int]:
    c: Counter[str] = Counter()
    limit = 1 << width
    for k, v in items:
        ks = str(k).strip()
        val = int(ks, 16) if ks.lower().startswith("0x") else int(ks, 2)
        iv = int(v)
        if not (0 <= val < limit and iv == v and iv >= 0):
            raise ValueError(f"Invalid count entry ({k!r}, {v!r}) for width {width}")
        if iv:
            c[format(val, f"0{width}b")] += iv
    return dict(c)


def fetch_once(batch_dir: Path) -> str:
    from pyqpanda3.qcloud import QCloudJob

    batch_dir = batch_dir.resolve()
    if (batch_dir / "finish").exists():
        return "SAVED"
    if (batch_dir / "submission_error.json").exists():
        return "REFUSED"
    if not (batch_dir / "id.json").exists():
        return "NOT_SUBMITTED"

    jid = json.loads((batch_dir / "id.json").read_text(encoding="utf-8"))
    job_spec = json.loads((batch_dir / "job.json").read_text(encoding="utf-8"))
    attempt = json.loads((batch_dir / "attempt").read_text(encoding="utf-8"))
    if sha256_file(batch_dir / "job.json") != attempt["job_hash"]:
        raise RuntimeError(f"job.json modified after submission in {batch_dir}")

    job = QCloudJob(jid["id"])
    t = job.query()
    status = t.job_status().name
    info: dict[str, Any] = {
        "checked": now_iso(),
        "status": status,
        "error": str(t.error_message())[:280],
    }
    try:
        info["timing"] = t.timing_info()
    except Exception:
        pass
    atomic_write_json(batch_dir / "cloud.json", info, indent=None)
    with (batch_dir / "events.jsonl").open("a", encoding="utf-8") as f:
        print(json.dumps(info, ensure_ascii=False), file=f)

    if status != "FINISHED":
        return status

    raw = job.result(keys=["probCount"])
    payload = json.loads(raw.origin_data()).get("obj", {}).get("probCount", [])
    if not payload:
        raise RuntimeError("Empty probCount payload on FINISHED job")
    _atomic_write_gz(batch_dir / "probCount.json.gz", payload)

    sdk_counts = raw.get_counts_list()
    _atomic_write_gz(batch_dir / "raw.json.gz", sdk_counts)
    if not (len(sdk_counts) == len(job_spec["circuits"]) == len(payload)):
        raise RuntimeError(
            f"Length mismatch: sdk={len(sdk_counts)}, spec={len(job_spec['circuits'])}, payload={len(payload)}"
        )

    normalized: list[dict[str, int]] = []
    expected_shots = int(job_spec["shots"])
    for cs, a_dict, p_entry in zip(job_spec["circuits"], sdk_counts, payload):
        width = len(cs["phys"])
        norm_sdk = normalize_counts(a_dict.items(), width)
        p_obj = json.loads(p_entry) if isinstance(p_entry, str) else p_entry
        norm_raw = normalize_counts(zip(p_obj["key"], p_obj["value"], strict=True), width)
        if norm_sdk != norm_raw:
            raise RuntimeError(f"3-way verification failed: SDK counts != raw probCount in {batch_dir}")
        if sum(norm_sdk.values()) != expected_shots or expected_shots != int(jid["shots"]):
            raise RuntimeError(f"Shot count mismatch: {sum(norm_sdk.values())} != {expected_shots}")
        normalized.append(norm_sdk)

    _atomic_write_gz(batch_dir / "counts.json.gz", normalized)
    tracked = ["probCount.json.gz", "raw.json.gz", "counts.json.gz", "job.json", "submitted.ir", "id.json"]
    atomic_write_json(
        batch_dir / "finish",
        {
            "time": now_iso(),
            "shots": len(normalized) * expected_shots,
            "sha": {k: sha256_file(batch_dir / k) for k in tracked},
        },
        indent=1,
    )
    return "SAVED"


def cross_check_uniqc(batch_dirs: list[Path]) -> list[dict[str, Any]]:
    """Independently re-query completed batches through UniQC OriginQAdapter."""
    adapter = load_originq_adapter()
    reports: list[dict[str, Any]] = []
    for p in batch_dirs:
        p = p.resolve()
        if not (p / "id.json").is_file():
            continue
        jid = json.loads((p / "id.json").read_text(encoding="utf-8"))
        adapter.restore_batch_context(jid["id"], int(jid["n"]), int(jid["shots"]))
        v = adapter.query(jid["id"])
        rec: dict[str, Any] = {"checked": now_iso(), "batch": p.name, "status": str(v["status"])}
        if (p / "finish").exists():
            saved = json.loads(gzip.decompress((p / "counts.json.gz").read_bytes()))

            def _canon(d: dict[str, int]) -> dict[int, int]:
                return {
                    int(b, 16 if str(b).lower().startswith("0x") else 2): int(c)
                    for b, c in d.items()
                    if c
                }

            assert len(v["result"]) == len(saved)
            matches = sum(_canon(raw) == _canon(known) for raw, known in zip(v["result"], saved))
            rec["equal"] = matches
            rec["expected"] = len(saved)
            if matches != len(saved):
                raise RuntimeError(f"UniQC cross-check mismatch on {p.name}: {matches}/{len(saved)}")
        reports.append(rec)
        print(f"[uniqc-check] {rec}")
    return reports


def main() -> None:
    ap = argparse.ArgumentParser(description="Read-only OriginQ batch retriever & 3-way verifier.")
    ap.add_argument("batch_dirs", nargs="+", type=Path)
    ap.add_argument("--rounds", type=int, default=1, help="Polling rounds (default: 1)")
    ap.add_argument("--poll-seconds", type=float, default=25.0)
    ap.add_argument("--stop-on-receipt", action="store_true")
    ap.add_argument("--cross-check-uniqc", action="store_true", help="Also verify via OriginQAdapter.query")
    args = ap.parse_args()

    _ = init_originq_service()
    pending = list(args.batch_dirs)
    for r in range(args.rounds):
        later: list[Path] = []
        for p in pending:
            try:
                state = fetch_once(p)
            except Exception as exc:
                print(f"[error] {p.name}: {type(exc).__name__}: {exc}")
                state = "FETCH_ERROR"
            print(f"{now_iso()} {p.name} {state}", flush=True)
            if state not in {"SAVED", "FAILED", "CANCELLED", "CANCELED", "REFUSED"}:
                later.append(p)
        if not later or (len(later) < len(pending) and args.stop_on_receipt):
            break
        pending = later
        if r + 1 < args.rounds:
            time.sleep(args.poll_seconds)

    if args.cross_check_uniqc:
        cross_check_uniqc(args.batch_dirs)


if __name__ == "__main__":
    main()
