#!/usr/bin/env python3
"""Offline self-test suite for uniqc-real-chip (zero cloud calls, zero shots spent)."""
from __future__ import annotations

import gzip
import json
import math
import tempfile
import unittest
from pathlib import Path

import numpy as np

from checkup_core import (
    FAILED,
    PHI,
    THETA,
    YES,
    counts_to_dist,
    ideal_2q,
    rphi_matrix,
    score_probes,
)
from light_loader import atomic_write_json, fold_virtual_rz, make_marker_flags, ops_to_originir
from retrieve_verify import normalize_counts
from screen_build import build_screen
from screen_grade import grade_batch
from select_region import run_selection
from submit_guarded import mint_approval, validate_and_submit


def _seq(names: str):
    return [(THETA, PHI[n], n) for n in names.split()]


def _simulate_exact_circuit(width: int, ops: list[list], shots: int) -> dict[str, int]:
    """Exact statevector simulation for small/parallel synthetic circuits (counts in LSB rightmost)."""
    # For testing packed independent probes cleanly, simulate each connected component separately
    parent = list(range(width))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for op in ops:
        if op[0] == "cz":
            ra, rb = find(int(op[1])), find(int(op[2]))
            if ra != rb:
                parent[rb] = ra

    comps: dict[int, list[int]] = {}
    for i in range(width):
        comps.setdefault(find(i), []).append(i)

    rng = np.random.default_rng(12345)
    # Sample independent components and combine bit columns (col i == c[i])
    samples = np.zeros((shots, width), dtype=np.int8)
    for nodes in comps.values():
        m = len(nodes)
        idx_map = {q: pos for pos, q in enumerate(nodes)}
        v = np.zeros(1 << m, dtype=complex)
        v[0] = 1.0
        for op in ops:
            act = op[0]
            q0 = int(op[1])
            if q0 not in idx_map:
                continue
            p0 = idx_map[q0]
            if act == "z":
                ang = float(op[2])
                for s in range(1 << m):
                    bit = (s >> (m - 1 - p0)) & 1
                    v[s] *= np.exp(0.5j * ang if bit else -0.5j * ang)
            elif act == "r":
                u = rphi_matrix(math.pi / 2.0, float(op[2]))
                v = _apply_1q(v, u, p0, m)
            elif act == "x":
                u = rphi_matrix(math.pi / 2.0, 0.0)
                u = u @ u
                v = _apply_1q(v, u, p0, m)
            elif act == "cz":
                p1 = idx_map[int(op[2])]
                for s in range(1 << m):
                    if ((s >> (m - 1 - p0)) & 1) and ((s >> (m - 1 - p1)) & 1):
                        v[s] *= -1.0
        probs = np.abs(v) ** 2
        probs /= probs.sum()
        draws = rng.choice(1 << m, size=shots, p=probs)
        for pos, q in enumerate(nodes):
            samples[:, q] = (draws >> (m - 1 - pos)) & 1

    # Pack into LSB-rightmost binary strings (c[width-1]...c[0])
    out: dict[str, int] = {}
    for row in samples:
        key = "".join("1" if b else "0" for b in row[::-1])
        out[key] = out.get(key, 0) + 1
    return out


def _apply_1q(v: np.ndarray, u: np.ndarray, pos: int, n: int) -> np.ndarray:
    t = v.reshape((1 << pos, 2, 1 << (n - 1 - pos)))
    t = np.einsum("ab,ibj->iaj", u, t)
    return t.reshape(-1)


class RealChipSkillTest(unittest.TestCase):
    def test_2q_bit_order_regression(self):
        """Regression test for the chip_checkup 2Q bit-order bug (01 vs 10 swap)."""
        a = _seq("sqrtX sqrtY sqrtX sqrtY sqrtX sqrtY")
        b = _seq("sqrtX sqrtW sqrtX sqrtY sqrtW sqrtX")
        np.testing.assert_allclose(ideal_2q(a, b), [0.25, 0.5, 0.125, 0.125])
        for first, second, counts in [
            (a, b, {"00": 2, "01": 1, "10": 4, "11": 1}),
            (b, a, {"00": 2, "01": 4, "10": 1, "11": 1}),
        ]:
            meta = {
                "kind": "cz",
                "edge": [7, 12],
                "m": 6,
                "p_exp": ideal_2q(first, second).tolist(),
            }
            (row,) = score_probes([meta], [counts])
            self.assertEqual(row["数值"], 1.0)
            self.assertEqual(row["判定"], YES)
        # Explicitly check direct counts_to_dist mapping
        np.testing.assert_allclose(counts_to_dist({"01": 1}, 2, 1, 0), [0, 0, 1, 0])

    def test_virtual_rz_folding_exact(self):
        """Virtual RZ folding must match exact Z-basis measurement probabilities."""
        ops = [
            ("z", 0, 0.7),
            ("s", 0),
            ("z", 1, -1.1),
            ("r", 1, 0.4),
            ("cz", 0, 1),
            ("z", 0, 1.3),
            ("s", 0),
            ("s", 1),
            ("z", 0, 0.9),  # terminal RZ discarded
            ("z", 1, -0.5),
        ]
        folded = fold_virtual_rz(2, ops)
        self.assertTrue(all(op[0] in {"r", "cz"} for op in folded))

        def state_probs(op_list):
            v = np.array([1, 0, 0, 0], dtype=complex)
            for op in op_list:
                if op[0] == "z":
                    u = np.diag([np.exp(-0.5j * op[2]), np.exp(0.5j * op[2])])
                    v = _apply_1q(v, u, op[1], 2)
                elif op[0] == "s":
                    v = _apply_1q(v, rphi_matrix(math.pi / 2, 0.0), op[1], 2)
                elif op[0] == "r":
                    v = _apply_1q(v, rphi_matrix(math.pi / 2, op[2]), op[1], 2)
                elif op[0] == "cz":
                    v[3] *= -1.0
            return np.abs(v) ** 2

        np.testing.assert_allclose(state_probs(ops), state_probs(folded), atol=1e-12)

    def test_marker_asymmetry_and_normalize(self):
        for w in (2, 5, 16, 40):
            flags = make_marker_flags(w)
            self.assertNotEqual(flags, [w - 1 - i for i in reversed(flags)])
        norm_hex = normalize_counts([("0x5", 10), ("0x0", 5)], 4)
        norm_bin = normalize_counts([("0101", 10), ("0000", 5)], 4)
        self.assertEqual(norm_hex, norm_bin)

    def test_end_to_end_screen_grade_select_and_guards(self):
        """Full offline pipeline: live hex patch -> parallel & apart screen -> grade -> 1D/2D/tree -> submit guards."""
        # Build a 12-qubit 2D heavy-hex-like patch (two 6-cycles sharing an edge + tail)
        nodes = [0, 1, 2, 10, 11, 12, 20, 21, 22, 30, 31, 32]
        edges = [
            [0, 1], [1, 2], [0, 10], [2, 12], [10, 11], [11, 12],
            [10, 20], [12, 22], [20, 21], [21, 22], [21, 31], [30, 31], [31, 32],
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            live_path = root / "live.json"
            atomic_write_json(
                live_path,
                {"chip": "WK_C180_3", "nodes": nodes, "edges": edges},
                indent=1,
            )

            # 1. Build both parallel and apart screens (includes noiseless preflight audit)
            p_dir = root / "screen_par"
            a_dir = root / "screen_apart"
            audit_p = build_screen(live_path, p_dir, mode="parallel", shots=400, max_width=8)
            audit_a = build_screen(live_path, a_dir, mode="apart", shots=400, max_width=8)
            self.assertEqual(audit_p["probes"], 5 * len(nodes) + 3 * len(edges))
            self.assertEqual(audit_a["probes"], audit_p["probes"])
            self.assertGreaterEqual(audit_a["circuits"], audit_p["circuits"])

            # 2. Synthesize noisy-free counts for screen_par, corrupt qubit 32 to be bad (red)
            spec = json.loads((p_dir / "job.json").read_text(encoding="utf-8"))
            sim_counts = []
            for c in spec["circuits"]:
                cdict = _simulate_exact_circuit(len(c["phys"]), c["ops"], spec["shots"])
                if 32 in c["phys"] and c["tag"] != "marker":
                    # Randomize qubit 32 bit so q32 and edge 31-32 fail grading
                    pos32 = c["phys"].index(32)
                    rng = np.random.default_rng(7)
                    bad = {}
                    for k, cnt in cdict.items():
                        for _ in range(cnt):
                            chars = list(k)
                            chars[len(c["phys"]) - 1 - pos32] = "1" if rng.random() < 0.5 else "0"
                            nk = "".join(chars)
                            bad[nk] = bad.get(nk, 0) + 1
                    cdict = bad
                sim_counts.append(cdict)
            with gzip.open(p_dir / "counts.json.gz", "wt", encoding="utf-8") as f:
                json.dump(sim_counts, f)

            # 3. Grade batch + plot
            summary = grade_batch(p_dir, plot_png=True)
            self.assertTrue((p_dir / "health.png").is_file())
            self.assertTrue((p_dir / "scores.csv").is_file())
            details = json.loads((p_dir / "details.json").read_text(encoding="utf-8"))
            self.assertEqual(details["q32"]["mark"], FAILED)
            self.assertEqual(details["q10"]["mark"], YES)

            # 4. Region selection (chain, cluster2d, tree) MUST avoid red qubit 32!
            sel_chain = run_selection(live_path, p_dir / "details.json", "chain", [6, 8])
            sel_2d = run_selection(live_path, p_dir / "details.json", "cluster2d", [6, 9])
            sel_tree = run_selection(live_path, p_dir / "details.json", "tree", [7])
            self.assertNotIn(32, sel_chain["selections"]["8"]["phys"])
            self.assertEqual(sel_chain["selections"]["8"]["red"], 0)
            self.assertNotIn(32, sel_2d["selections"]["9"]["phys"])
            self.assertEqual(sel_2d["selections"]["9"]["red"], 0)
            self.assertGreaterEqual(sel_2d["selections"]["9"]["cycle_rank"], 2)
            self.assertNotIn(32, sel_tree["selections"]["7"]["phys"])
            self.assertEqual(sel_tree["selections"]["7"]["red"], 0)

            # 5. Guarded submitter checks:
            #    - experiment without approval.json must fail
            #    - experiment with approval.json passes dry-run without submitting
            #    - OriginIR syntax check passes
            exp_dir = root / "exp1"
            exp_dir.mkdir()
            exp_phys = sel_2d["selections"]["6"]["phys"]
            exp_edges = sel_2d["selections"]["6"]["edges"]
            u0, v0 = exp_edges[0]
            exp_ops = [["r", exp_phys.index(u0), 0.0], ["cz", exp_phys.index(u0), exp_phys.index(v0)]]
            atomic_write_json(
                exp_dir / "job.json",
                {"chip": "WK_C180_3", "shots": 1000, "circuits": [{"phys": exp_phys, "ops": exp_ops, "tag": "test"}]},
                indent=1,
            )
            with self.assertRaises(RuntimeError):
                validate_and_submit(exp_dir, live_path=live_path, kind="experiment", execute=False, skip_adapter_dry_run=True)

            mint_approval(exp_dir, eligible_edges=exp_edges)
            res = validate_and_submit(exp_dir, live_path=live_path, kind="experiment", execute=False, skip_adapter_dry_run=True)
            self.assertFalse(res["executed"])
            self.assertEqual(res["total_shots"], 1000)

            # Verify non-resubmission lock blocks --execute if attempt exists
            (exp_dir / "attempt").write_text("locked", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                validate_and_submit(exp_dir, live_path=live_path, kind="experiment", execute=True, skip_adapter_dry_run=True)

            ir_txt = ops_to_originir(exp_phys, exp_ops)
            self.assertIn(f"CZ q[{u0}], q[{v0}]", ir_txt)
            self.assertIn(f"MEASURE q[{exp_phys[0]}], c[0]", ir_txt)


if __name__ == "__main__":
    unittest.main(verbosity=2)
