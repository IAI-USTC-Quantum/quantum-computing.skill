"""Lightweight UniQC loader & native OriginIR utilities.

Avoids the ~100s top-level `import uniqc` cold start by loading only the
requested adapter submodule directly (~0.02s), while preserving full support
for OriginQ cloud config (~/.uniqc/config.yaml) and strict native-gate IR.
"""
from __future__ import annotations

import datetime
import hashlib
import importlib
import importlib.machinery
import importlib.util
import json
import logging
import math
import os
import sys
import types
from pathlib import Path
from typing import Any, Iterable, Sequence

import yaml

# Default search order for local UnifiedQuantum source tree (fast stubbed import)
DEFAULT_UNIQC_REPOS = [
    Path.home() / "projects" / "uniqc-dev" / "UnifiedQuantum",
]


def now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(Path(path).read_bytes())


def atomic_write_json(path: Path, obj: Any, *, indent: int | None = 1) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(
        obj,
        indent=indent,
        separators=(",", ":") if indent is None else None,
        ensure_ascii=False,
        default=lambda x: x.tolist() if hasattr(x, "tolist") else str(x),
        allow_nan=False,
    )
    tmp = path.with_name(path.name + ".partial")
    with tmp.open("w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def create_exclusive(path: Path, content: str | Any) -> None:
    """Create a file exclusively ('x') with fsync so idempotent locks never clobber."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = (
        content
        if isinstance(content, str)
        else json.dumps(content, indent=1, ensure_ascii=False, allow_nan=False)
    )
    with path.open("x", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())


def _find_uniqc_pkg_root() -> Path | None:
    env_repo = os.environ.get("UNIQC_REPO") or os.environ.get("U")
    candidates: list[Path] = []
    if env_repo:
        p = Path(env_repo).expanduser()
        candidates.extend([p / "uniqc", p])
    for repo in DEFAULT_UNIQC_REPOS:
        candidates.append(repo / "uniqc")
    # Also scan sys.path without importing top-level uniqc/__init__.py
    for sp in sys.path:
        if sp:
            candidates.append(Path(sp) / "uniqc")
    for cand in candidates:
        if (cand / "backend_adapter" / "task" / "adapters" / "originq_adapter.py").is_file():
            return cand.resolve()
    return None


def _ensure_stubbed_packages(pkg_root: Path, chain: Sequence[str]) -> None:
    """Register lightweight package stubs so submodule imports skip uniqc/__init__.py."""
    if "uniqc" in sys.modules:
        return
    base_parent = pkg_root.parent
    for name in chain:
        if name in sys.modules:
            continue
        mod = types.ModuleType(name)
        mod.__path__ = [str(base_parent.joinpath(*name.split(".")))]
        mod.__package__ = name
        mod.__spec__ = importlib.machinery.ModuleSpec(name, None, is_package=True)
        sys.modules[name] = mod


def load_originq_adapter(*, quiet: bool = True):
    """Return an OriginQAdapter instance in ~0.02s without full uniqc workflow import."""
    if quiet:
        logging.disable(logging.WARNING)
    pkg_root = _find_uniqc_pkg_root()
    if pkg_root is not None:
        _ensure_stubbed_packages(
            pkg_root,
            [
                "uniqc",
                "uniqc.backend_adapter",
                "uniqc.backend_adapter.task",
                "uniqc.backend_adapter.task.adapters",
            ],
        )
    mod = importlib.import_module("uniqc.backend_adapter.task.adapters.originq_adapter")
    return mod.OriginQAdapter()


def load_uniqc_config(config_path: Path | None = None) -> dict[str, Any]:
    """Load ~/.uniqc/config.yaml safely (never print or log returned secrets)."""
    p = config_path or (Path.home() / ".uniqc" / "config.yaml")
    if not p.is_file():
        raise FileNotFoundError(
            f"UniQC config not found at {p}. Configure credentials with `uniqc config init`."
        )
    return yaml.safe_load(p.read_text(encoding="utf-8")) or {}


def init_originq_service(config_path: Path | None = None):
    """Initialize pyqpanda3 QCloudService using active profile in ~/.uniqc/config.yaml."""
    from pyqpanda3.qcloud import QCloudService

    conf = load_uniqc_config(config_path)
    profile = conf.get("active_profile", "default")
    token = conf.get(profile, {}).get("originq", {}).get("token")
    if not token:
        raise RuntimeError(
            f"OriginQ token missing in ~/.uniqc/config.yaml profile '{profile}'."
        )
    return QCloudService(api_key=token)


def fold_virtual_rz(n_qubits: int, ops: Iterable[Sequence[Any]]) -> list[list[Any]]:
    """Fold virtual RZ rotations into subsequent RPhi(pi/2, phi) axis angles.

    Terminal RZ gates before Z-basis measurement are discarded (unobservable in Z).
    Accepted input ops:
      - ('z', q, angle)         -> virtual Z phase update
      - ('r', q, phi)           -> RPhi(pi/2, phi)
      - ('s', q)                -> alias for RPhi(pi/2, 0.0) (SX)
      - ('x', q)                -> two RPhi(pi/2, 0.0) pulses (virtual-Z conjugated)
      - ('cz', q0, q1)          -> diagonal CZ (commutes with virtual Z!)
    """
    phase = [0.0] * n_qubits
    out: list[list[Any]] = []
    for op in ops:
        gate = op[0]
        if gate == "z":
            phase[int(op[1])] += float(op[2])
        elif gate == "cz":
            out.append(["cz", int(op[1]), int(op[2])])
        elif gate == "r":
            q = int(op[1])
            phi = math.remainder(float(op[2]) - phase[q], 2.0 * math.pi)
            out.append(["r", q, phi])
        elif gate == "s":
            q = int(op[1])
            phi = math.remainder(-phase[q], 2.0 * math.pi)
            out.append(["r", q, phi])
        elif gate == "x":
            q = int(op[1])
            phi = math.remainder(-phase[q], 2.0 * math.pi)
            out.append(["r", q, phi])
            out.append(["r", q, phi])
        else:
            raise ValueError(f"Unsupported gate in fold_virtual_rz: {op!r}")
    return out


def ops_to_originir(phys: Sequence[int], ops: Iterable[Sequence[Any]]) -> str:
    """Compile explicit physical-qubit native op list into official OriginIR.

    Classical bit mapping is strictly `MEASURE q[phys[i]], c[i]`, matching
    UniQC / OriginQ little-endian output strings where c[0] is the rightmost bit.
    """
    if not phys:
        raise ValueError("phys must be non-empty")
    if len(phys) != len(set(phys)):
        raise ValueError(f"Duplicate physical qubits in phys: {phys}")
    lines = [f"QINIT {max(phys) + 1}", f"CREG {len(phys)}"]
    for op in ops:
        gate = op[0]
        i = phys[int(op[1])]
        if gate == "cz":
            j = phys[int(op[2])]
            lines.append(f"CZ q[{i}], q[{j}]")
        elif gate == "x":
            lines.append(f"RPhi q[{i}], ({math.pi / 2:.15f}, 0.0)")
            lines.append(f"RPhi q[{i}], ({math.pi / 2:.15f}, 0.0)")
        elif gate == "r":
            lines.append(f"RPhi q[{i}], ({math.pi / 2:.15f}, {float(op[2]):.15f})")
        elif gate == "z":
            lines.append(f"RZ q[{i}], ({float(op[2]):.15f})")
        else:
            raise ValueError(f"Unsupported native op: {op!r}")
    for c_idx, q_phys in enumerate(phys):
        lines.append(f"MEASURE q[{q_phys}], c[{c_idx}]")
    return "\n".join(lines) + "\n"


def make_marker_flags(width: int) -> list[int]:
    """Deterministic asymmetric (non-palindromic) X-marker indices for bit-order verification."""
    if width <= 1:
        return [0] if width == 1 else []
    flags = [i for i in range(width) if (i * 7 + 3) % 13 < 5]
    # Ensure non-empty and strongly asymmetric under bit reversal
    if not flags:
        flags = [0]
    rev = [width - 1 - i for i in reversed(flags)]
    if flags == rev:
        if 0 in flags:
            flags = [i for i in flags if i != 0]
        else:
            flags = [0] + flags
    return sorted(flags)


def make_marker_circuit(phys: Sequence[int], tag: str = "marker") -> dict[str, Any]:
    flags = make_marker_flags(len(phys))
    ops = [["x", idx] for idx in flags]
    return {
        "phys": list(phys),
        "ops": ops,
        "tag": tag,
        "flags": flags,
        "meta": [],
    }
