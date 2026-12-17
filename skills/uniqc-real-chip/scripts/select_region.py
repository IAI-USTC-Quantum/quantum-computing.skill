#!/usr/bin/env python3
"""Select optimal 1D chains, 2D compact clusters, or branching trees from chip_checkup grades.

Ranks candidate subgraphs by:
  1) Minimum red (❌) objects (nodes + edges),
  2) Minimum weighted failure risk (combining fresh 80% + optional prior 20%),
  3) Topology compactness (highest induced edge density / lowest diameter for 2D/tree),
  4) Maximum green (✅) count.
"""
from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

import networkx as nx
import numpy as np

from checkup_core import FAILED, YES
from light_loader import atomic_write_json, now_iso, sha256_file


def _obj_risk(
    key: str, fresh: dict[str, Any], prior: dict[str, Any] | None
) -> tuple[int, float, int]:
    """Return (is_red, weighted_loss, is_green) for a qubit ('q12') or edge ('12-13')."""
    a = fresh[key]
    b = prior.get(key, a) if prior else a

    def _loss(x: dict[str, Any]) -> float:
        fs = [v for v in (x.get("F") or {}).values() if v is not None and np.isfinite(v)]
        avg_f = float(x.get("avgF") or (np.mean(fs) if fs else 0.0))
        min_f = float(min(fs) if fs else 0.0)
        deficit = 0.70 * (1.0 - avg_f) + 0.30 * (1.0 - min_f)
        if key.startswith("q"):
            ro = float(x.get("readout", 0.0))
            return 0.46 * deficit + 3.0 * (1.0 - ro)
        return 1.40 * deficit

    is_red = 1 if a.get("mark") == FAILED else 0
    loss = 0.80 * _loss(a) + 0.20 * _loss(b)
    is_green = 1 if a.get("mark") == YES else 0
    return is_red, float(loss), is_green


def _build_weighted_graph(
    live: dict[str, Any], fresh: dict[str, Any], prior: dict[str, Any] | None
) -> nx.Graph:
    g = nx.Graph()
    node_set = set(int(q) for q in live["nodes"])
    for u, v in live["edges"]:
        u, v = sorted((int(u), int(v)))
        if u not in node_set or v not in node_set:
            continue
        uk, vk, ek = f"q{u}", f"q{v}", f"{u}-{v}"
        if uk not in fresh or vk not in fresh or ek not in fresh:
            continue
        for q, qk in ((u, uk), (v, vk)):
            if q not in g:
                r, c, gr = _obj_risk(qk, fresh, prior)
                g.add_node(q, red=r, cost=c, green=gr, detail=fresh[qk])
        er, ec, egr = _obj_risk(ek, fresh, prior)
        g.add_edge(u, v, red=er, cost=ec, green=egr, detail=fresh[ek])
    return g


def _summarize_subgraph(
    g: nx.Graph, phys: list[int], edges: list[tuple[int, int]]
) -> dict[str, Any]:
    nd = [g.nodes[q] for q in phys]
    ed = [g[u][v] for u, v in edges]
    red = sum(d["red"] for d in nd) + sum(d["red"] for d in ed)
    green = sum(d["green"] for d in nd) + sum(d["green"] for d in ed)
    cost = sum(d["cost"] for d in nd) + sum(d["cost"] for d in ed)
    sub = nx.Graph()
    sub.add_nodes_from(phys)
    sub.add_edges_from(edges)
    diam = int(nx.diameter(sub)) if len(phys) > 1 and nx.is_connected(sub) else 0
    cycles = len(nx.cycle_basis(sub))
    return {
        "n": len(phys),
        "phys": list(phys),
        "edges": [list(e) for e in edges],
        "red": int(red),
        "green": int(green),
        "cost": round(float(cost), 4),
        "diameter": diam,
        "cycle_rank": cycles,
        "min_readout": round(float(min(d["detail"]["readout"] for d in nd)), 4),
        "mean_readout": round(float(np.mean([d["detail"]["readout"] for d in nd])), 4),
        "min_cz_F": round(float(min((d["detail"].get("avgF") or 0.0) for d in ed)), 4) if ed else None,
        "mean_cz_F": round(float(np.mean([(d["detail"].get("avgF") or 0.0) for d in ed])), 4) if ed else None,
        "node_marks": "".join(d["detail"]["mark"] for d in nd),
        "edge_marks": "".join(d["detail"]["mark"] for d in ed),
    }


def select_chain(g: nx.Graph, size: int, beam_width: int = 8000) -> dict[str, Any]:
    """Beam-search (exact for small N) optimal simple path of length `size`."""
    if size < 1:
        raise ValueError("size must be >= 1")
    frontier: list[tuple[int, float, int, tuple[int, ...]]] = [
        (g.nodes[v]["red"], g.nodes[v]["cost"], -g.nodes[v]["green"], (v,))
        for v in sorted(g.nodes())
    ]
    for _step in range(1, size):
        nxt: list[tuple[int, float, int, tuple[int, ...]]] = []
        for r, c, neg_gr, path in frontier:
            last = path[-1]
            used = set(path)
            for nb in g.neighbors(last):
                if nb in used:
                    continue
                nd = g.nodes[nb]
                ed = g[last][nb]
                nxt.append(
                    (
                        r + nd["red"] + ed["red"],
                        c + nd["cost"] + ed["cost"],
                        neg_gr - nd["green"] - ed["green"],
                        path + (nb,),
                    )
                )
        if not nxt:
            raise RuntimeError(f"No contiguous simple chain of length {size} exists on active graph.")
        # Keep canonical orientation when final length is reached; prune by beam otherwise
        nxt.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
        frontier = nxt[:beam_width]

    # Deduplicate reversed duplicates on final set
    best = min(
        frontier,
        key=lambda item: (item[0], item[1], item[2], min(item[3], item[3][::-1])),
    )
    phys = list(best[3])
    if phys[0] > phys[-1]:
        phys.reverse()
    edges = [tuple(sorted((u, v))) for u, v in zip(phys, phys[1:])]
    return _summarize_subgraph(g, phys, edges)


def select_cluster_2d(g: nx.Graph, size: int) -> dict[str, Any]:
    """Select compact 2D connected subgraph maximizing induced edges/cycles while minimizing red/risk."""
    best_rank = None
    best_phys: list[int] | None = None
    best_edges: list[tuple[int, int]] | None = None

    for seed in sorted(g.nodes()):
        chosen: list[int] = [seed]
        chosen_set = {seed}
        while len(chosen) < size:
            cands = set()
            for u in chosen:
                for nb in g.neighbors(u):
                    if nb not in chosen_set:
                        cands.add(nb)
            if not cands:
                break

            def _cand_key(q: int) -> tuple:
                inc_edges = [g[q][u] for u in chosen if g.has_edge(q, u)]
                add_red = g.nodes[q]["red"] + sum(e["red"] for e in inc_edges)
                add_cost = g.nodes[q]["cost"] + sum(e["cost"] for e in inc_edges) / max(1, len(inc_edges))
                # Prefer closing cycles / compact neighborhood (higher degree into chosen)
                deg_in = len(inc_edges)
                add_green = g.nodes[q]["green"] + sum(e["green"] for e in inc_edges)
                return (add_red, -deg_in, add_cost, -add_green, q)

            nxt = min(cands, key=_cand_key)
            chosen.append(nxt)
            chosen_set.add(nxt)

        if len(chosen) != size:
            continue
        sub = g.subgraph(chosen)
        edges = sorted(tuple(sorted((u, v))) for u, v in sub.edges())
        red_nodes = sum(g.nodes[q]["red"] for q in chosen)
        red_edges = sum(g[u][v]["red"] for u, v in edges)
        cost = sum(g.nodes[q]["cost"] for q in chosen) + sum(g[u][v]["cost"] for u, v in edges) / max(1, len(edges)) * (size - 1)
        diam = int(nx.diameter(sub)) if size > 1 else 0
        green = sum(g.nodes[q]["green"] for q in chosen) + sum(g[u][v]["green"] for u, v in edges)
        rank = (red_nodes + red_edges, diam, -len(edges), cost, -green, tuple(sorted(chosen)))
        if best_rank is None or rank < best_rank:
            best_rank = rank
            best_phys = sorted(chosen)
            best_edges = edges

    if best_phys is None or best_edges is None:
        raise RuntimeError(f"No connected 2D cluster of size {size} exists on active graph.")
    return _summarize_subgraph(g, best_phys, best_edges)


def select_tree(g: nx.Graph, size: int, max_degree: int = 3) -> dict[str, Any]:
    """Select low-diameter branching tree (e.g. Y-tree / dual-branch) minimizing red/risk."""
    best_rank = None
    best_phys: list[int] | None = None
    best_edges: list[tuple[int, int]] | None = None

    for root in sorted(g.nodes()):
        chosen = [root]
        chosen_set = {root}
        tree_edges: list[tuple[int, int]] = []
        deg: dict[int, int] = defaultdict(int)
        depth: dict[int, int] = {root: 0}

        while len(chosen) < size:
            options = []
            for parent in chosen:
                if deg[parent] >= max_degree:
                    continue
                for nb in g.neighbors(parent):
                    if nb in chosen_set:
                        continue
                    nd = g.nodes[nb]
                    ed = g[parent][nb]
                    options.append(
                        (
                            nd["red"] + ed["red"],
                            depth[parent] + 1,  # keep tree shallow
                            nd["cost"] + ed["cost"],
                            -(nd["green"] + ed["green"]),
                            nb,
                            parent,
                        )
                    )
            if not options:
                break
            _, d_new, _, _, nb, parent = min(options)
            chosen.append(nb)
            chosen_set.add(nb)
            tree_edges.append(tuple(sorted((parent, nb))))
            deg[parent] += 1
            deg[nb] += 1
            depth[nb] = d_new

        if len(chosen) != size:
            continue
        sub = nx.Graph()
        sub.add_nodes_from(chosen)
        sub.add_edges_from(tree_edges)
        red = sum(g.nodes[q]["red"] for q in chosen) + sum(g[u][v]["red"] for u, v in tree_edges)
        cost = sum(g.nodes[q]["cost"] for q in chosen) + sum(g[u][v]["cost"] for u, v in tree_edges)
        diam = int(nx.diameter(sub)) if size > 1 else 0
        green = sum(g.nodes[q]["green"] for q in chosen) + sum(g[u][v]["green"] for u, v in tree_edges)
        rank = (red, diam, cost, -green, tuple(chosen))
        if best_rank is None or rank < best_rank:
            best_rank = rank
            best_phys = chosen
            best_edges = sorted(tree_edges)

    if best_phys is None or best_edges is None:
        raise RuntimeError(f"No tree of size {size} (max_degree={max_degree}) exists on active graph.")
    return _summarize_subgraph(g, best_phys, best_edges)


def run_selection(
    live_path: Path,
    details_path: Path,
    topology: str,
    sizes: list[int],
    *,
    prior_path: Path | None = None,
    out_path: Path | None = None,
    max_degree: int = 3,
    beam_width: int = 8000,
) -> dict[str, Any]:
    live = json.loads(live_path.read_text(encoding="utf-8"))
    fresh = json.loads(details_path.read_text(encoding="utf-8"))
    prior = json.loads(prior_path.read_text(encoding="utf-8")) if prior_path else None
    g = _build_weighted_graph(live, fresh, prior)

    selections: dict[str, Any] = {}
    for sz in sizes:
        if topology == "chain":
            res = select_chain(g, sz, beam_width=beam_width)
        elif topology == "cluster2d":
            res = select_cluster_2d(g, sz)
        elif topology == "tree":
            res = select_tree(g, sz, max_degree=max_degree)
        else:
            raise ValueError(f"Unknown topology: {topology}")
        selections[str(sz)] = res
        print(
            f"[ok] {topology} n={sz}: red={res['red']} green={res['green']} "
            f"diam={res['diameter']} edges={len(res['edges'])} "
            f"RO={res['min_readout']:.3f}/{res['mean_readout']:.3f} "
            f"CZ_F={res['min_cz_F']}/{res['mean_cz_F']} phys={res['phys']}"
        )

    payload = {
        "at": now_iso(),
        "chip": live["chip"],
        "topology": topology,
        "live_sha256": sha256_file(live_path),
        "details_sha256": sha256_file(details_path),
        "prior_sha256": sha256_file(prior_path) if prior_path else None,
        "selections": selections,
    }
    if out_path is not None:
        atomic_write_json(out_path, payload, indent=1)
    return payload


def main() -> None:
    ap = argparse.ArgumentParser(description="Select optimal physical region from chip_checkup grades.")
    ap.add_argument("--live", type=Path, required=True)
    ap.add_argument("--details", type=Path, required=True)
    ap.add_argument("--prior", type=Path, default=None, help="Optional prior details.json (20%% weight)")
    ap.add_argument("--topology", choices=["chain", "cluster2d", "tree"], default="chain")
    ap.add_argument("--sizes", required=True, help="Comma-separated qubit counts, e.g. 6,10,16 or 50")
    ap.add_argument("--max-degree", type=int, default=3, help="Max vertex degree for --topology tree")
    ap.add_argument("--beam-width", type=int, default=8000, help="Beam width for long 1D chains")
    ap.add_argument("--out", type=Path, default=None, help="Output selection.json path")
    args = ap.parse_args()
    sizes = [int(x) for x in args.sizes.split(",") if x.strip()]
    run_selection(
        args.live,
        args.details,
        args.topology,
        sizes,
        prior_path=args.prior,
        out_path=args.out,
        max_degree=args.max_degree,
        beam_width=args.beam_width,
    )


if __name__ == "__main__":
    main()
