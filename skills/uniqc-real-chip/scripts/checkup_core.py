"""Self-contained, bit-order-corrected chip_checkup math & 3-tier grading engine.

Incorporates the critical 2-qubit bit-order fix (cbit0=1, cbit1=0) validated
against UniQC/OriginQ little-endian strings (c[1]c[0] where c[0] is LSB) and
zero external repository dependencies.
"""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Any

import numpy as np

THETA = math.pi / 2.0
PHI = {"sqrtX": 0.0, "sqrtY": math.pi / 2.0, "sqrtW": math.pi / 4.0}

SHOTS_DEFAULT = 2000
DEPTHS_DEFAULT = (2, 6, 10)

YES, UNCERTAIN, FAILED = "✅", "🟡", "❌"

# Readout thresholds (e_q = (e0 + e1) / 2)
RO_TH = {"bad": 0.35, "mid": 0.25, "extreme": 0.90}

# Multi-depth Neill F_XEB thresholds: {depth: (good, mid)}
GATE_TH = {
    "1q": {2: (0.85, 0.60), 6: (0.80, 0.55), 10: (0.75, 0.50)},
    "cz": {2: (0.70, 0.40), 6: (0.62, 0.35), 10: (0.55, 0.30)},
}


def rphi_matrix(theta: float, phi: float) -> np.ndarray:
    c, s = math.cos(theta / 2.0), math.sin(theta / 2.0)
    return np.array(
        [[c, -1j * np.exp(-1j * phi) * s], [-1j * np.exp(1j * phi) * s, c]],
        dtype=complex,
    )


def draw_seq(m: int, rng) -> list[tuple[float, float, str]]:
    """Generate m consecutive non-repeating pi/2 gates from {sqrtX, sqrtY, sqrtW}."""
    names = list(PHI.keys())
    seq: list[tuple[float, float, str]] = []
    prev = None
    for _ in range(m):
        choices = [g for g in names if g != prev]
        g = rng.choice(choices)
        prev = g
        seq.append((THETA, PHI[g], g))
    return seq


def ideal_1q(seq: list[tuple[float, float, str]]) -> np.ndarray:
    v = np.array([1.0, 0.0], dtype=complex)
    for theta, phi, _ in seq:
        v = rphi_matrix(theta, phi) @ v
    v /= np.linalg.norm(v)
    return np.abs(v) ** 2


def ideal_2q(
    seq0: list[tuple[float, float, str]], seq1: list[tuple[float, float, str]]
) -> np.ndarray:
    """Ideal 4-outcome probability vector indexed by 2 * bit(seq0) + bit(seq1)."""
    v = np.array([1.0, 0.0, 0.0, 0.0], dtype=complex)
    for k in range(len(seq0)):
        v2 = v.reshape(2, 2)
        v2 = rphi_matrix(seq0[k][0], seq0[k][1]) @ v2
        v2 = v2 @ rphi_matrix(seq1[k][0], seq1[k][1]).T
        v2[1, 1] *= -1.0
        v = v2.reshape(4)
    v /= np.linalg.norm(v)
    return np.abs(v) ** 2


def counts_to_dist(
    counts: dict[str, int], n_bits: int, cbit0: int, cbit1: int | None = None
) -> np.ndarray:
    """Convert UniQC/OriginQ LSB-rightmost counts dict into a 2**n_bits probability vector.

    For 1-qubit: idx = bit(cbit0).
    For 2-qubit: idx = bit(cbit0) + 2 * bit(cbit1), i.e., cbit0 is LOW bit, cbit1 is HIGH bit.
    Since probes measure seq0 -> c[0], seq1 -> c[1] and ideal_2q puts seq0 as HIGH bit,
    2-qubit scoring MUST call counts_to_dist(counts, 2, cbit0=1, cbit1=0).
    """
    out: dict[int, int] = {}
    for k, c in counts.items():
        s = str(k).strip()
        if s[:2].lower() == "0b":
            v = int(s[2:], 2)
        elif s[:2].lower() == "0x":
            v = int(s[2:], 16)
        else:
            v = int(s, 2)
        if n_bits == 1:
            idx = (v >> cbit0) & 1
        else:
            assert cbit1 is not None
            idx = ((v >> cbit0) & 1) + 2 * ((v >> cbit1) & 1)
        out[idx] = out.get(idx, 0) + int(c)
    tot = sum(out.values())
    if tot <= 0:
        raise ValueError("Empty counts dictionary")
    return np.array([out.get(i, 0) / tot for i in range(1 << n_bits)], dtype=float)


def self_entropy(p: np.ndarray) -> float:
    arr = np.asarray(p, dtype=float)
    mask = arr > 0
    return float(-np.sum(arr[mask] * np.log2(arr[mask])))


def cross_entropy(p: np.ndarray, q: np.ndarray) -> float:
    pa = np.asarray(p, dtype=float)
    qa = np.asarray(q, dtype=float)
    mask = (pa > 0) & (qa > 0)
    return float(-np.sum(pa[mask] * np.log2(qa[mask])))


def fxeb_neill(p_meas: np.ndarray, p_exp: np.ndarray, d: int) -> float | None:
    """Neill relative-entropy fidelity: 1.0 = exact ideal, 0.0 = uniform noise."""
    p_unif = np.full(len(p_exp), 1.0 / d, dtype=float)
    num = cross_entropy(p_unif, p_exp) - cross_entropy(p_meas, p_exp)
    den = cross_entropy(p_unif, p_exp) - self_entropy(p_exp)
    if abs(den) < 1e-12:
        return None
    return float(num / den)


def judge_ro(e0: float, e1: float) -> tuple[str, str]:
    eq = 0.5 * (e0 + e1)
    if e0 > RO_TH["extreme"] or e1 > RO_TH["extreme"]:
        return FAILED, f"读出极端失效 e0={e0:.3f} e1={e1:.3f}"
    if eq >= RO_TH["bad"]:
        return FAILED, f"e_q={eq:.3f} 超红线"
    if eq >= RO_TH["mid"]:
        return UNCERTAIN, f"e_q={eq:.3f} 偏高"
    return YES, f"e_q={eq:.3f} (e0={e0:.3f}, e1={e1:.3f})"


def judge_multi_depth(kind: str, fs: dict[int, float]) -> tuple[str, str]:
    """3-tier joint grading across depths (2, 6, 10) with monotonicity check."""
    name = "单门" if kind == "1q" else "双门"
    for m, f in sorted(fs.items()):
        if f is None or not math.isfinite(f) or f < -0.30 or f > 1.15:
            return FAILED, f"{name} m={m} F={f} 超物理范围"
    tol = 0.05
    oks = 0
    lows = 0
    for m, f in fs.items():
        # Interpolate fallback threshold if custom depths are used
        if m in GATE_TH[kind]:
            good, mid = GATE_TH[kind][m]
        else:
            ref_m = min(GATE_TH[kind], key=lambda k: abs(k - m))
            good, mid = GATE_TH[kind][ref_m]
        if f >= good - tol:
            oks += 1
        if f < mid:
            lows += 1
    detail = " ".join(f"m={m}:{f:.3f}" for m, f in sorted(fs.items()))
    ms = sorted(fs)
    mono = all(fs[ms[i]] >= fs[ms[i + 1]] - 0.06 for i in range(len(ms) - 1))
    tag = "" if mono else " ⚠非单调"
    if lows == len(fs):
        return FAILED, f"{name} {detail}（各档失效）{tag}"
    if oks == len(fs):
        return YES, f"{name} {detail}{tag}"
    return UNCERTAIN, f"{name} {detail}（档间混合）{tag}"


def score_probes(
    meta_list: list[dict[str, Any]], counts_list: list[dict[str, int]]
) -> list[dict[str, Any]]:
    """Score unpacked probe marginals with the bit-order-fixed 2-qubit convention."""
    if len(meta_list) != len(counts_list):
        raise ValueError(f"meta/counts length mismatch: {len(meta_list)} vs {len(counts_list)}")
    ro_acc: dict[int, dict[str, float]] = defaultdict(dict)
    gate_acc: dict[tuple[str, Any], dict[int, list[float]]] = defaultdict(lambda: defaultdict(list))

    for m, counts in zip(meta_list, counts_list):
        kind = m["kind"]
        if kind == "ro":
            dist = counts_to_dist(counts, 1, 0)
            q = int(m["q"])
            if m["g"] == "g0":
                ro_acc[q]["e0"] = float(dist[1])
            else:
                ro_acc[q]["e1"] = float(dist[0])
        elif kind == "1q":
            dist = counts_to_dist(counts, 1, 0)
            f = fxeb_neill(dist, np.asarray(m["p_exp"], dtype=float), 2)
            if f is not None:
                gate_acc[("1q", int(m["q"]))][int(m["m"])].append(f)
        elif kind == "cz":
            # seq0 -> c[0] (HIGH bit in ideal_2q), seq1 -> c[1] (LOW bit in ideal_2q)
            dist = counts_to_dist(counts, 2, cbit0=1, cbit1=0)
            f = fxeb_neill(dist, np.asarray(m["p_exp"], dtype=float), 4)
            if f is not None:
                edge = tuple(int(x) for x in m["edge"])
                gate_acc[("cz", edge)][int(m["m"])].append(f)
        else:
            raise ValueError(f"Unknown probe kind: {kind}")

    rows: list[dict[str, Any]] = []
    for q in sorted(ro_acc):
        e0 = ro_acc[q].get("e0", 1.0)
        e1 = ro_acc[q].get("e1", 1.0)
        eq = 0.5 * (e0 + e1)
        mark, note = judge_ro(e0, e1)
        rows.append(
            {
                "对象": f"q{q}",
                "类型": "读出",
                "数值": round(1.0 - eq, 4),
                "判定": mark,
                "备注": note,
            }
        )
    for (kind, target), by_m in sorted(
        gate_acc.items(), key=lambda kv: (0 if kv[0][0] == "1q" else 1, kv[0][1])
    ):
        fs = {m: float(np.mean(vals)) for m, vals in by_m.items()}
        mark, note = judge_multi_depth(kind, fs)
        obj_name = f"q{target}" if kind == "1q" else f"{target[0]}-{target[1]}"
        rows.append(
            {
                "对象": obj_name,
                "类型": "单门" if kind == "1q" else "双门",
                "数值": round(float(np.mean(list(fs.values()))), 4),
                "判定": mark,
                "备注": note,
            }
        )
    return rows
