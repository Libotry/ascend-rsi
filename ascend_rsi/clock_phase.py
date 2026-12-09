"""Same-node clock alignment estimation and conservative Prefill/Decode phase hints.

Invariants:
- Never claim cross-node clock alignment without external synchronized hardware clock proof.
- Same-node alignment requires matching non-unknown node_id, syscnt_enable=True,
  matching counter frequency, and bounded wall-to-monotonic residual (< 5 ms).
- Phase inference produces strictly labeled heuristic hints (`phase_hint`); it
  never overwrites user-declared `phase` or claims `verified`.
"""
from __future__ import annotations

import re
from typing import Any


def _int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def analyze_same_node_clocks(
    profiler_infos: list[dict[str, Any]],
    summary_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate whether ranks on the same host share a consistent monotonic clock domain."""
    by_node: dict[str, list[dict[str, Any]]] = {}
    for info in profiler_infos:
        rk = str(info.get("rank_key") or "")
        if ":" not in rk:
            continue
        node, _ = rk.split(":", 1)
        if not node or node == "unknown":
            continue
        by_node.setdefault(node, []).append(info)

    row_starts: dict[str, int] = {}
    for r in summary_rows or []:
        if r.get("available") and r.get("start_ns") is not None:
            rk = str(r["rank_key"])
            val = int(r["start_ns"])
            if rk not in row_starts or val < row_starts[rk]:
                row_starts[rk] = val

    nodes_report = []
    aligned_nodes = []
    for node, items in sorted(by_node.items()):
        if len(items) < 2:
            continue
        freqs = set()
        offsets = []
        syscnt_all = True
        for it in items:
            si = it.get("start_info") or {}
            ei = it.get("end_info") or {}
            if si.get("syscnt_enable") is not True:
                syscnt_all = False
            freq = _int_or_none(si.get("freq"))
            if freq is not None:
                freqs.add(freq)
            col_end = _int_or_none(ei.get("collectionTimeEnd"))
            mono_end = _int_or_none(ei.get("MonotonicTimeEnd"))
            if col_end is not None and mono_end is not None:
                offsets.append((it["rank_key"], col_end - mono_end))
        residual_ns = None
        if len(offsets) >= 2:
            vals = [o for _, o in offsets]
            residual_ns = max(vals) - min(vals)
        aligned = (
            syscnt_all
            and len(freqs) == 1
            and residual_ns is not None
            and residual_ns <= 5_000_000  # <= 5 ms wall-to-monotonic residual
        )
        # Compute per-rank step start skew relative to earliest rank on this same node.
        node_ranks = [it["rank_key"] for it in items]
        starts_present = {rk: row_starts[rk] for rk in node_ranks if rk in row_starts}
        skew_ms = {}
        earliest_rank = None
        latest_rank = None
        max_skew_ms = None
        if aligned and len(starts_present) >= 2:
            min_start = min(starts_present.values())
            for rk, st in sorted(starts_present.items()):
                skew_ms[rk] = round((st - min_start) / 1_000_000.0, 4)
            earliest_rank = min(starts_present, key=starts_present.get)
            latest_rank = max(starts_present, key=starts_present.get)
            max_skew_ms = round((max(starts_present.values()) - min_start) / 1_000_000.0, 4)
        if aligned:
            aligned_nodes.append(node)
        nodes_report.append({
            "node_id": node,
            "rank_count": len(items),
            "syscnt_enabled_all": syscnt_all,
            "freq_mhz": next(iter(freqs)) if len(freqs) == 1 else None,
            "wall_monotonic_residual_ms": None if residual_ns is None else round(residual_ns / 1_000_000.0, 4),
            "same_node_aligned": aligned,
            "earliest_rank": earliest_rank,
            "latest_rank": latest_rank,
            "max_start_skew_ms": max_skew_ms,
            "rank_start_skew_ms": skew_ms,
        })

    multi_node = len(by_node) > 1
    scope = "none"
    if aligned_nodes and not multi_node:
        scope = "same_node_verified"
    elif aligned_nodes and multi_node:
        scope = "same_node_only_cross_node_unaligned"
    return {
        "clock_alignment_scope": scope,
        "cross_node_aligned": False,
        "nodes": nodes_report,
        "limitations": (
            ["Cross-node clock alignment is NOT established; skew is valid only within each aligned host node"]
            if multi_node
            else (
                ["Same-node clock alignment is estimated from host syscnt/monotonic metadata (residual <= 5 ms), not PTP hardware sync"]
                if aligned_nodes
                else ["Insufficient monotonic/syscnt metadata to establish clock alignment"]
            )
        ),
    }


def _first_dim_from_shape(shape_text: str) -> int | None:
    """Extract leading token/batch dimension from Ascend shape string like '\"1024,1280;...\"'."""
    if not shape_text or shape_text in ("unknown", "N/A"):
        return None
    cleaned = shape_text.strip().strip('"').split(";", 1)[0]
    nums = re.findall(r"\d+", cleaned)
    if not nums:
        return None
    try:
        return int(nums[0])
    except ValueError:
        return None


def infer_phase_hints(hotspots: list[dict[str, Any]]) -> dict[str, Any]:
    """Infer conservative Prefill/Decode heuristic hints from attention & GEMM operator shapes.

    Never claims `verified` — always emits `confidence="heuristic_from_op_shapes"`.
    """
    prefill_signals = []
    decode_signals = []
    chunked_signals = []
    seen = set()
    for h in hotspots:
        if h.get("kind") != "compute":
            continue
        name = str(h.get("name") or "")
        lname = name.lower()
        shape = str(h.get("shape") or "")
        m_dim = _first_dim_from_shape(shape)
        key = (name, shape)
        if key in seen:
            continue
        seen.add(key)
        if "increflashattention" in lname or ("pagedattention" in lname and m_dim is not None and m_dim <= 8):
            decode_signals.append(f"{name} (leading_dim={m_dim})")
        elif "promptflashattention" in lname or ("flashattention" in lname and "chunk" in lname):
            if m_dim is not None and m_dim >= 64:
                chunked_signals.append(f"{name} (leading_dim={m_dim})")
            else:
                prefill_signals.append(f"{name} (leading_dim={m_dim})")
        elif "flashattention" in lname and m_dim is not None:
            if m_dim >= 64:
                prefill_signals.append(f"{name} (leading_dim={m_dim})")
            elif m_dim <= 4:
                decode_signals.append(f"{name} (leading_dim={m_dim})")
        elif any(k in lname for k in ("quantmatmul", "groupquantgemm", "matmul")) and m_dim is not None:
            if m_dim >= 128 and len(prefill_signals) < 3:
                prefill_signals.append(f"{name} (M={m_dim})")
            elif m_dim <= 8 and len(decode_signals) < 3:
                decode_signals.append(f"{name} (M={m_dim})")

    if chunked_signals and not decode_signals:
        value = "prefill_or_chunked_prefill_likely"
    elif prefill_signals and decode_signals:
        value = "mixed_prefill_and_decode_likely"
    elif prefill_signals:
        value = "prefill_likely"
    elif decode_signals:
        value = "decode_likely"
    else:
        value = "unknown"

    evidence = (chunked_signals[:3] + prefill_signals[:3] + decode_signals[:3])[:6]
    return {
        "inferred_phase": value,
        "confidence": "heuristic_from_op_shapes",
        "verified": False,
        "evidence": evidence,
        "note": "Heuristic hint from operator names/leading dimensions; verify against serving request metadata.",
    }
