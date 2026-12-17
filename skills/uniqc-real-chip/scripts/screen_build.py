#!/usr/bin/env python3
"""Build compressed parallel (or crosstalk-isolated) chip_checkup screening batches.

Compresses full-chip readout + 1Q + CZ 3-depth probes (normally ~1,279 serial
circuits on WK_C180) into ~48 parallel circuits (<= 40 qubits/circuit) with
non-palindromic bit-order markers and an automatic noiseless preflight audit.
"""
from __future__ import annotations

import argparse
import collections
import itertools
import json
import math
import random
from pathlib import Path
from typing import Any

import networkx as nx
import numpy as np

from checkup_core import (
    DEPTHS_DEFAULT,
    SHOTS_DEFAULT,
    YES,
    draw_seq,
    ideal_1q,
    ideal_2q,
    rphi_matrix,
    score_probes,
)
from light_loader import atomic_write_json, make_marker_circuit, ops_to_originir


def _build_raw_probes(
    nodes: list[int],
    edges: list[tuple[int, int]],
    depths: tuple[int, ...],
    seed_base: int,
) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []

    # 1. Readout probes (g0, g1)
    for q in nodes:
        tasks.append(
            {
                "phys": [q],
                "ops": [["z", 0, 0.0]],
                "meta": {"kind": "ro", "q": q, "g": "g0"},
            }
        )
        tasks.append(
            {
                "phys": [q],
                "ops": [["x", 0]],
                "meta": {"kind": "ro", "q": q, "g": "g1"},
            }
        )

    # 2. Single-qubit multi-depth XEB probes (bias-filtered max(p) >= 0.85)
    for q in nodes:
        for m in depths:
            sd = seed_base + q * 100 + m * 10
            while True:
                seq = draw_seq(m, random.Random(sd))
                p_exp = ideal_1q(seq)
                if float(np.max(p_exp)) >= 0.85:
                    break
                sd += 1
            ops = [["r", 0, float(phi)] for (_th, phi, _name) in seq]
            tasks.append(
                {
                    "phys": [q],
                    "ops": ops,
                    "meta": {
                        "kind": "1q",
                        "q": q,
                        "m": m,
                        "seed": sd,
                        "p_exp": p_exp.tolist(),
                    },
                }
            )

    # 3. Two-qubit CZ multi-depth XEB probes (bias-filtered max(p) >= 0.50)
    for a, b in edges:
        for m in depths:
            sd = seed_base + 500_000 + a * 1000 + b * 100 + m * 10
            while True:
                rng = random.Random(sd)
                s0 = draw_seq(m, rng)
                s1 = draw_seq(m, rng)
                p_exp = ideal_2q(s0, s1)
                if float(np.max(p_exp)) >= 0.50:
                    break
                sd += 1
            ops = []
            for k in range(m):
                ops.append(["r", 0, float(s0[k][1])])
                ops.append(["r", 1, float(s1[k][1])])
                ops.append(["cz", 0, 1])
            tasks.append(
                {
                    "phys": [a, b],
                    "ops": ops,
                    "meta": {
                        "kind": "cz",
                        "edge": [a, b],
                        "m": m,
                        "seed": sd,
                        "p_exp": p_exp.tolist(),
                    },
                }
            )
    return tasks


def _pack_parallel(tasks: list[dict[str, Any]], max_width: int) -> list[dict[str, Any]]:
    grouped: dict[tuple, list[dict[str, Any]]] = collections.defaultdict(list)
    for t in tasks:
        m = t["meta"]
        grouped[(m["kind"], m.get("m", m.get("g")))].append(t)
    circuits: list[dict[str, Any]] = []
    for tag, items in grouped.items():
        batches: list[tuple[list[dict[str, Any]], set[int]]] = []
        for t in items:
            t_phys = set(t["phys"])
            for subset, used in batches:
                if len(used) + len(t_phys) <= max_width and not (used & t_phys):
                    subset.append(t)
                    used.update(t_phys)
                    break
            else:
                batches.append(([t], set(t_phys)))
        for subset, _ in batches:
            circuits.append(_merge_probes(subset, str(tag)))
    return circuits


def _pack_apart(
    tasks: list[dict[str, Any]], graph: nx.Graph, max_width: int, shuffle_seed: int
) -> list[dict[str, Any]]:
    """Crosstalk-isolated packing: pairwise distance >= 3 between probe supports."""
    grouped: dict[tuple, list[dict[str, Any]]] = collections.defaultdict(list)
    for t in tasks:
        m = t["meta"]
        grouped[(m["kind"], m.get("m", m.get("g")))].append(t)
    circuits: list[dict[str, Any]] = []
    for tag, items in grouped.items():
        supports = [
            set(q for i in t["phys"] for q in ([i] + list(graph.neighbors(i))))
            for t in items
        ]
        conflict = nx.Graph()
        conflict.add_nodes_from(range(len(items)))
        for i, j in itertools.combinations(range(len(items)), 2):
            if supports[i] & supports[j]:
                conflict.add_edge(i, j)
        colors = nx.coloring.greedy_color(conflict, strategy="saturation_largest_first")
        by_color: dict[int, list[int]] = collections.defaultdict(list)
        for idx, col in colors.items():
            by_color[col].append(idx)
        probe_w = len(items[0]["phys"])
        cap = max(1, max_width // probe_w)
        for group in by_color.values():
            for off in range(0, len(group), cap):
                sub_ids = group[off : off + cap]
                assert all(
                    not (supports[a] & supports[b])
                    for a, b in itertools.combinations(sub_ids, 2)
                )
                circuits.append(_merge_probes([items[i] for i in sub_ids], str(tag)))
    random.Random(shuffle_seed).shuffle(circuits)
    return circuits


def _merge_probes(probes: list[dict[str, Any]], tag: str) -> dict[str, Any]:
    phys = [q for t in probes for q in t["phys"]]
    assert len(phys) == len(set(phys))
    ops: list[list[Any]] = []
    meta: list[dict[str, Any]] = []
    for t in probes:
        local_map = [phys.index(q) for q in t["phys"]]
        meta.append({"positions": local_map, "probe": t["meta"]})
        for op in t["ops"]:
            if op[0] == "cz":
                ops.append(["cz", local_map[int(op[1])], local_map[int(op[2])]])
            elif op[0] == "x":
                ops.append(["x", local_map[int(op[1])]])
            else:
                ops.append([op[0], local_map[int(op[1])], float(op[2])])
    return {"phys": phys, "ops": ops, "tag": tag, "meta": meta}


def verify_screen_spec(
    spec: dict[str, Any], nodes: list[int], edges: list[tuple[int, int]], depths: tuple[int, ...]
) -> dict[str, Any]:
    """Noiseless preflight verification: coverage, exact amplitudes, spectator unpacking, 100% green."""
    expected = {
        (kind, q, m)
        for q in nodes
        for kind, vals in [("ro", ("g0", "g1")), ("1q", depths)]
        for m in vals
    }
    expected |= {("cz", tuple(e), m) for e in edges for m in depths}

    seen: set[tuple] = set()
    max_err = 0.0
    rng = np.random.default_rng(623)
    all_meta: list[dict[str, Any]] = []
    all_counts: list[dict[str, int]] = []
    node_set = set(nodes)
    edge_set = {tuple(sorted(e)) for e in edges}

    for circ in spec["circuits"]:
        phy = circ["phys"]
        assert len(phy) == len(set(phy)) and set(phy) <= node_set
        # Validate native OriginIR serialization & edge legality
        for op in circ["ops"]:
            if op[0] == "cz":
                e = tuple(sorted((phy[int(op[1])], phy[int(op[2])])))
                assert e in edge_set, f"Illegal CZ edge {e}"
        _ = ops_to_originir(phy, circ["ops"])
        if circ["tag"] == "marker":
            continue
        flat_pos = sorted(i for t in circ["meta"] for i in t["positions"])
        assert flat_pos == list(range(len(phy)))
        for entry in circ["meta"]:
            a = entry["probe"]
            pos = entry["positions"]
            item = a["q"] if "q" in a else tuple(a["edge"])
            if "q" in a:
                assert [phy[i] for i in pos] == [item]
            else:
                assert tuple(phy[i] for i in pos) == item
            key = (a["kind"], item, a.get("m", a.get("g")))
            assert key not in seen, f"Duplicate probe {key}"
            seen.add(key)

            # Exact local statevector verification directly from packed ops
            v = np.zeros(1 << len(pos), dtype=complex)
            v[0] = 1.0
            cz_cnt = 0
            for op in circ["ops"]:
                act = op[0]
                if act == "cz":
                    assert (op[2] in pos) == (op[1] in pos)
                if op[1] not in pos:
                    continue
                if act == "z":
                    assert float(op[2]) == 0.0
                elif act == "cz":
                    cz_cnt += 1
                    v[-1] *= -1.0
                elif act == "x":
                    g = rphi_matrix(math.pi / 2.0, 0.0)
                    g = g @ g
                    if len(pos) == 2:
                        g = np.kron(g, np.eye(2)) if pos[0] == op[1] else np.kron(np.eye(2), g)
                    v = g @ v
                elif act == "r":
                    g = rphi_matrix(math.pi / 2.0, float(op[2]))
                    if len(pos) == 2:
                        g = np.kron(g, np.eye(2)) if pos[0] == op[1] else np.kron(np.eye(2), g)
                    v = g @ v
                else:
                    raise ValueError(f"Unexpected op {op!r}")
            assert cz_cnt == (a["m"] if len(pos) == 2 else 0)
            prob = np.abs(v) ** 2
            ref = np.asarray(
                a["p_exp"] if "p_exp" in a else ([1.0, 0.0] if a["g"] == "g0" else [0.0, 1.0]),
                dtype=float,
            )
            max_err = max(max_err, float(np.max(np.abs(prob - ref))))

            # Synthetic full-width spectator unpacking test (LSB rightmost)
            bits = rng.integers(0, 2, size=(len(prob), len(phy)))
            for j, idx in enumerate(pos):
                bits[:, idx] = (np.arange(len(prob)) >> (len(pos) - 1 - j)) & 1
            weights = np.rint(prob * (1 << 24)).astype(int)
            # Unpack exactly like screen_grade.py does:
            packed = bits[:, pos] @ (1 << np.arange(len(pos)))
            hist = np.bincount(packed, weights=weights, minlength=1 << len(pos))
            marginal = {format(i, f"0{len(pos)}b"): int(c) for i, c in enumerate(hist) if c > 0}
            all_meta.append(a)
            all_counts.append(marginal)

    assert seen == expected, f"Coverage mismatch: got {len(seen)} expected {len(expected)}"
    assert max_err < 1e-10, f"Amplitude mismatch: {max_err}"
    rows = score_probes(all_meta, all_counts)
    bad = [r for r in rows if r["判定"] != YES]
    assert not bad, f"Noiseless preflight failed grading on {len(bad)} objects: {bad[:3]}"
    return {
        "probes": len(seen),
        "circuits": len(spec["circuits"]),
        "total_shots": len(spec["circuits"]) * spec["shots"],
        "preflight_max_err": max_err,
        "graded_objects": len(rows),
    }


def build_screen(
    live_path: Path,
    out_dir: Path,
    *,
    mode: str = "parallel",
    shots: int = SHOTS_DEFAULT,
    depths: tuple[int, ...] = DEPTHS_DEFAULT,
    max_width: int = 40,
    seed_base: int = 261217000,
    qubit_subset: list[int] | None = None,
) -> dict[str, Any]:
    live = json.loads(live_path.read_text(encoding="utf-8"))
    nodes = sorted(int(q) for q in live["nodes"])
    edges = sorted({tuple(sorted((int(u), int(v)))) for u, v in live["edges"]})
    if qubit_subset is not None:
        qset = set(qubit_subset)
        edges = [e for e in edges if e[0] in qset and e[1] in qset]
        nodes = sorted(qset & set(nodes))

    tasks = _build_raw_probes(nodes, edges, depths, seed_base)
    if mode == "parallel":
        probe_circuits = _pack_parallel(tasks, max_width=max_width)
    elif mode == "apart":
        g = nx.Graph()
        g.add_nodes_from(nodes)
        g.add_edges_from(edges)
        probe_circuits = _pack_apart(tasks, g, max_width=max_width, shuffle_seed=seed_base + 4403)
    else:
        raise ValueError(f"Unknown mode: {mode}")

    markers = [
        make_marker_circuit(nodes[j : j + max_width])
        for j in range(0, len(nodes), max_width)
    ]
    circuits = markers + probe_circuits
    spec = {
        "chip": live["chip"],
        "mode": mode,
        "depths": list(depths),
        "shots": int(shots),
        "circuits": circuits,
    }
    audit = verify_screen_spec(spec, nodes, edges, depths)

    out_dir.mkdir(parents=True, exist_ok=True)
    # Keep a copy of effective live topology beside job.json
    sub_live = dict(live, nodes=nodes, edges=[list(e) for e in edges])
    atomic_write_json(out_dir / "live.json", sub_live, indent=1)
    atomic_write_json(out_dir / "probes.json", tasks, indent=None)
    atomic_write_json(out_dir / "job.json", spec, indent=None)
    print(
        f"[ok] {live['chip']} ({mode}): {audit['probes']} probes -> "
        f"{audit['circuits']} circuits ({len(markers)} markers), "
        f"total_shots={audit['total_shots']:,}, preflight_err={audit['preflight_max_err']:.2e} -> {out_dir}"
    )
    return audit


def main() -> None:
    ap = argparse.ArgumentParser(description="Build compressed parallel/apart chip_checkup job.")
    ap.add_argument("--live", type=Path, required=True, help="Path to live.json from snapshot_chip.py")
    ap.add_argument("--out-dir", type=Path, required=True, help="Output batch directory")
    ap.add_argument("--mode", choices=["parallel", "apart"], default="parallel")
    ap.add_argument("--shots", type=int, default=SHOTS_DEFAULT)
    ap.add_argument("--depths", default="2,6,10", help="Comma-separated depths (default: 2,6,10)")
    ap.add_argument("--max-width", type=int, default=40, help="Max qubits per parallel circuit")
    ap.add_argument("--seed", type=int, default=261217000)
    ap.add_argument("--qubits", default="", help="Optional comma-separated qubit subset")
    args = ap.parse_args()
    depths = tuple(int(x) for x in args.depths.split(",") if x.strip())
    qsub = [int(x) for x in args.qubits.split(",") if x.strip()] or None
    build_screen(
        args.live,
        args.out_dir,
        mode=args.mode,
        shots=args.shots,
        depths=depths,
        max_width=args.max_width,
        seed_base=args.seed,
        qubit_subset=qsub,
    )


if __name__ == "__main__":
    main()
