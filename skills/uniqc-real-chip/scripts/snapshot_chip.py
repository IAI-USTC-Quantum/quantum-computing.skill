#!/usr/bin/env python3
"""Read-only live topology & vendor-metadata snapshot for OriginQ chips.

Queries live available qubits and active edges directly from QCloudService
(never trusting stale local cache) and writes `<out_dir>/<chip>/live.json`.
"""
from __future__ import annotations

import argparse
from pathlib import Path

from light_loader import atomic_write_json, init_originq_service, now_iso


def snapshot_chips(
    chips: list[str], out_dir: Path, *, overwrite: bool = False
) -> dict[str, dict]:
    service = init_originq_service()
    results: dict[str, dict] = {}
    for chip in chips:
        target = out_dir / chip / "live.json"
        if target.exists() and not overwrite:
            print(f"[skip] {target} already exists (pass --overwrite to refresh)")
            continue
        b = service.backend(chip)
        c = b.chip_backend()
        avail = sorted(int(x) for x in b.chip_info().available_qubits())
        avail_set = set(avail)
        all_edges = sorted({tuple(sorted((int(u), int(v)))) for u, v in c.chip_topology_edges})
        active_edges = [list(e) for e in all_edges if e[0] in avail_set and e[1] in avail_set]
        nodes = sorted({q for e in active_edges for q in e})
        payload = {
            "chip": chip,
            "when": now_iso(),
            "available": avail,
            "topology": [list(e) for e in all_edges],
            "edges": active_edges,
            "nodes": nodes,
            "ro": {str(k): float(v) for k, v in (c.readout_fidelity or {}).items()},
            "sg": {str(k): float(v) for k, v in (c.single_gate_fidelity or {}).items()},
            "cz": [
                [int(i), int(j), float(f)]
                for (i, j), f in (c.double_gate_fidelity or {}).items()
            ],
        }
        atomic_write_json(target, payload, indent=1)
        results[chip] = payload
        print(
            f"[ok] {chip}: available={len(avail)}, connected_nodes={len(nodes)}, "
            f"active_edges={len(active_edges)}/{len(all_edges)} -> {target}"
        )
    return results


def main() -> None:
    ap = argparse.ArgumentParser(description="Read-only live topology snapshot for OriginQ chips.")
    ap.add_argument(
        "chips",
        nargs="*",
        default=["WK_C180_3", "WK_C180", "WK_C180_2"],
        help="Chip names (default: WK_C180_3 WK_C180 WK_C180_2)",
    )
    ap.add_argument("--out-dir", type=Path, default=Path("screen"), help="Output root directory")
    ap.add_argument("--overwrite", action="store_true", help="Overwrite existing live.json")
    args = ap.parse_args()
    snapshot_chips(args.chips, args.out_dir, overwrite=args.overwrite)


if __name__ == "__main__":
    main()
