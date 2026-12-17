#!/usr/bin/env python3
"""Unpack parallel chip_checkup counts, verify bit order, grade, plot, and diff drift."""
from __future__ import annotations

import argparse
import csv
import gzip
import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import networkx as nx
import numpy as np

from checkup_core import (
    FAILED,
    UNCERTAIN,
    YES,
    counts_to_dist,
    fxeb_neill,
    score_probes,
)
from light_loader import atomic_write_json


def _counts_to_bitmatrix(counts: dict[str, int], width: int) -> tuple[np.ndarray, np.ndarray]:
    """Decode fixed-width LSB-rightmost binary keys to (M, width) array where col i == c[i]."""
    keys = list(counts.keys())
    vals = np.array([int(counts[k]) for k in keys], dtype=np.int64)
    if not all(len(k) == width and set(k) <= {"0", "1"} for k in keys):
        sample = keys[:2]
        raise ValueError(f"Expected {width}-bit binary keys, got {sample}")
    bits = (
        np.frombuffer("".join(keys).encode("ascii"), dtype=np.uint8).reshape(-1, width)[:, ::-1]
        - 48
    )
    return bits, vals


def unpack_marginal(bits: np.ndarray, weights: np.ndarray, positions: list[int]) -> dict[str, int]:
    """Extract marginal histogram on logical indices `positions`, keeping c[0] rightmost."""
    packed = bits[:, positions] @ (1 << np.arange(len(positions), dtype=np.int64))
    hist = np.bincount(packed, weights=weights, minlength=1 << len(positions))
    return {format(i, f"0{len(positions)}b"): int(v) for i, v in enumerate(hist)}


def decode_batch(batch_dir: Path) -> tuple[list[dict[str, Any]], list[dict[str, int]], dict[str, Any]]:
    spec = json.loads((batch_dir / "job.json").read_text(encoding="utf-8"))
    with gzip.open(batch_dir / "counts.json.gz", "rt", encoding="utf-8") as f:
        counts_list = json.load(f)
    if len(spec["circuits"]) != len(counts_list):
        raise ValueError(f"Circuit count mismatch: {len(spec['circuits'])} vs {len(counts_list)}")

    all_meta: list[dict[str, Any]] = []
    all_marginals: list[dict[str, int]] = []
    order_check: dict[str, Any] = {}
    expected_shots = int(spec["shots"])

    for circ, cdict in zip(spec["circuits"], counts_list):
        phys = circ["phys"]
        bits, weights = _counts_to_bitmatrix(cdict, len(phys))
        if int(weights.sum()) != expected_shots:
            raise ValueError(f"Shots mismatch: {int(weights.sum())} != {expected_shots}")

        if circ["tag"] == "marker":
            truth = np.isin(np.arange(len(phys)), circ["flags"]).astype(float)
            avg = (weights @ bits) / float(weights.sum())
            reg_err = float(np.mean(np.abs(avg - truth)))
            rev_err = float(np.mean(np.abs(avg - truth[::-1])))
            order_check[str(phys[0])] = {
                "q": phys,
                "regular_err": reg_err,
                "reverse_err": rev_err,
                "truth": truth.tolist(),
                "avg": avg.tolist(),
            }
            continue

        for entry in circ["meta"]:
            m = entry["probe"]
            pos = entry["positions"]
            expected_phys = m["edge"] if m["kind"] == "cz" else [m["q"]]
            if [phys[i] for i in pos] != expected_phys:
                raise ValueError(f"Physical qubit alignment mismatch: {phys} @ {pos} vs {expected_phys}")
            marginal = unpack_marginal(bits, weights, pos)
            assert sum(marginal.values()) == expected_shots
            all_meta.append(m)
            all_marginals.append(marginal)

    if order_check:
        atomic_write_json(batch_dir / "order.json", order_check, indent=1)
        tot_reg = sum(v["regular_err"] * len(v["q"]) for v in order_check.values())
        tot_rev = sum(v["reverse_err"] * len(v["q"]) for v in order_check.values())
        if not (tot_reg < tot_rev):
            raise RuntimeError(
                f"BIT-ORDER CHECK FAILED! regular_err={tot_reg:.4f} >= reverse_err={tot_rev:.4f}. "
                "Do NOT score until classical bit endianness is resolved."
            )
    return all_meta, all_marginals, order_check


def grade_batch(
    batch_dir: Path,
    *,
    compare_path: Path | None = None,
    plot_png: bool = True,
) -> dict[str, Any]:
    spec = json.loads((batch_dir / "job.json").read_text(encoding="utf-8"))
    depths = set(int(d) for d in spec.get("depths", (2, 6, 10)))
    all_meta, all_marginals, _ = decode_batch(batch_dir)
    rows = score_probes(all_meta, all_marginals)

    details: dict[str, dict[str, Any]] = defaultdict(dict)
    for m, marg in zip(all_meta, all_marginals):
        k = m["kind"]
        label = f"{m['edge'][0]}-{m['edge'][1]}" if k == "cz" else f"q{m['q']}"
        entry = details[label]
        tot = sum(marg.values())
        if k == "ro":
            entry[m["g"]] = marg["1" if m["g"] == "g0" else "0"] / float(tot)
        else:
            prob = counts_to_dist(marg, 1, 0) if k == "1q" else counts_to_dist(marg, 2, 1, 0)
            p_exp = np.asarray(m["p_exp"], dtype=float)
            f_val = fxeb_neill(prob, p_exp, len(prob))
            entry.setdefault("F", {})[str(m["m"])] = f_val
            entry.setdefault("tvd", {})[str(m["m"])] = float(0.5 * np.sum(np.abs(prob - p_exp)))

    for r in rows:
        d = details[r["对象"]]
        d[r["类型"]] = r["判定"]
        if r["类型"] != "读出":
            d["avgF"] = r["数值"]

    for label, v in details.items():
        keys = ["读出", "单门"] if label.startswith("q") else ["双门"]
        flags = [v.get(k) for k in keys]
        if None in flags or set(int(m) for m in v.get("F", {})) != depths:
            v["mark"] = "未判"
        elif any(x is None or not np.isfinite(x) for x in v["F"].values()):
            v["mark"] = "未判"
        else:
            v["mark"] = FAILED if FAILED in flags else (UNCERTAIN if UNCERTAIN in flags else YES)
        if label.startswith("q"):
            v["readout"] = float(1.0 - 0.5 * (v["g0"] + v["g1"]))

    details_dict = dict(details)
    with (batch_dir / "scores.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    atomic_write_json(batch_dir / "scores.json", rows, indent=1)
    atomic_write_json(batch_dir / "details.json", details_dict, indent=1)

    g = nx.Graph()
    for name, s in details_dict.items():
        if name.startswith("q"):
            g.add_node(int(name[1:]), **s)
    for name, s in details_dict.items():
        if not name.startswith("q"):
            u, v = (int(x) for x in name.split("-"))
            g.add_edge(u, v, **s)

    def _filtered_comp(allowed: set[str]) -> dict[str, Any]:
        h = nx.Graph()
        h.add_nodes_from((n, d) for n, d in g.nodes(data=True) if d.get("mark") in allowed)
        h.add_edges_from(
            (u, v, d) for u, v, d in g.edges(data=True) if u in h and v in h and d.get("mark") in allowed
        )
        largest = sorted(max(nx.connected_components(h), key=len, default=[]))
        return {"nodes": h.number_of_nodes(), "edges": h.number_of_edges(), "largest_component": largest}

    summary = {
        "chip": spec["chip"],
        "mode": spec.get("mode", "parallel"),
        "读出": dict(Counter(r["判定"] for r in rows if r["类型"] == "读出")),
        "单门": dict(Counter(r["判定"] for r in rows if r["类型"] == "单门")),
        "双门": dict(Counter(r["判定"] for r in rows if r["类型"] == "双门")),
        "nodes": g.number_of_nodes(),
        "edges": g.number_of_edges(),
        "strict_green": _filtered_comp({YES}),
        "no_red": _filtered_comp({YES, UNCERTAIN}),
    }

    if compare_path is not None and compare_path.is_file():
        prev = json.loads(compare_path.read_text(encoding="utf-8"))
        newly_bad, recovered, changed = [], [], []
        for k in sorted(set(details_dict) & set(prev)):
            old_m, new_m = prev[k].get("mark"), details_dict[k].get("mark")
            if old_m != new_m:
                changed.append({"obj": k, "before": old_m, "after": new_m})
                if new_m == FAILED:
                    newly_bad.append(k)
                elif old_m == FAILED and new_m == YES:
                    recovered.append(k)
        summary["drift"] = {
            "compared_to": str(compare_path),
            "newly_failed": newly_bad,
            "recovered": recovered,
            "total_flips": len(changed),
            "flips": changed[:60],
        }

    atomic_write_json(batch_dir / "summary.json", summary, indent=1)

    if plot_png:
        _plot_health_map(g, summary, batch_dir / "health.png")

    print(
        f"[ok] graded {spec['chip']}: nodes={summary['nodes']} edges={summary['edges']} | "
        f"RO={summary['读出']} 1Q={summary['单门']} CZ={summary['双门']} | "
        f"strict_green_comp={len(summary['strict_green']['largest_component'])}, "
        f"no_red_comp={len(summary['no_red']['largest_component'])}"
    )
    return summary


def _plot_health_map(g: nx.Graph, summary: dict[str, Any], out_png: Path) -> None:
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception:
        return

    color_map = {YES: "#1b8a5a", UNCERTAIN: "#d99b1e", FAILED: "#c93b2b"}
    nodes = sorted(g.nodes())
    if nodes and max(nodes) < 180:
        pos = {q: (q % 10, -(q // 10)) for q in nodes}
    else:
        pos = nx.spring_layout(g, seed=42)

    fig, ax = plt.subplots(figsize=(8.5, 11.0), dpi=140)
    for u, v, d in g.edges(data=True):
        c = color_map.get(d.get("mark"), "#888888")
        ax.plot(
            [pos[u][0], pos[v][0]],
            [pos[u][1], pos[v][1]],
            color=c,
            lw=2.4,
            alpha=0.85,
            zorder=1,
        )
    xs = [pos[q][0] for q in nodes]
    ys = [pos[q][1] for q in nodes]
    cs = [color_map.get(g.nodes[q].get("mark"), "#888888") for q in nodes]
    ax.scatter(xs, ys, c=cs, s=210, edgecolors="#153447", linewidths=0.8, zorder=2)
    for q in nodes:
        ax.text(pos[q][0], pos[q][1], str(q), ha="center", va="center", fontsize=6.5, color="#ffffff", fontweight="bold", zorder=3)
    def _fmt_counts(d: dict[str, int]) -> str:
        return f"OK={d.get(YES, 0)} WARN={d.get(UNCERTAIN, 0)} BAD={d.get(FAILED, 0)}"

    ax.set_title(
        f"{summary['chip']} ({summary['mode']}) | RO({_fmt_counts(summary['读出'])}) | "
        f"1Q({_fmt_counts(summary['单门'])}) | CZ({_fmt_counts(summary['双门'])})",
        fontsize=8.8,
    )
    ax.axis("off")
    fig.tight_layout()
    fig.savefig(out_png)
    plt.close(fig)


def main() -> None:
    ap = argparse.ArgumentParser(description="Grade chip_checkup parallel batch counts.")
    ap.add_argument("batch_dir", type=Path, help="Directory with job.json and counts.json.gz")
    ap.add_argument("--compare", type=Path, default=None, help="Prior details.json for drift diff")
    ap.add_argument("--no-plot", action="store_true", help="Skip health.png generation")
    args = ap.parse_args()
    grade_batch(args.batch_dir, compare_path=args.compare, plot_png=not args.no_plot)


if __name__ == "__main__":
    main()
