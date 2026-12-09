"""Same-stream operator sequence scanning and conservative timeline segmentation.

Invariants:
- Sequence patterns NEVER cross stream boundaries; global time proximity across
  different streams is never treated as a dependency chain.
- Conversion/small-kernel clusters are labeled strictly as unverified fusion or
  launch-pressure candidates (no tensor address/semantic redundancy proof).
- Heuristic Prefill/Decode segmentation outputs `candidate_segments` only; it
  never overrides user-selected windows or claims verified serving phases.
"""
from __future__ import annotations

import re
from typing import Any


def _ms(ns: int | float) -> float:
    return round(float(ns) / 1_000_000.0, 4)


def _is_conversion(name: str, op_type: str = "") -> bool:
    text = (name + " " + op_type).lower()
    return any(k in text for k in ("cast", "transdata", "transpose", "permute", "contiguous", "format", "reformat"))


def _first_dim(shape: str) -> int | None:
    if not shape or shape in ("unknown", "N/A"):
        return None
    first = shape.strip().strip('"').split(";", 1)[0]
    nums = re.findall(r"\d+", first)
    if not nums:
        return None
    try:
        return int(nums[0])
    except ValueError:
        return None


def scan_stream_patterns(
    events: list[dict[str, Any]],
    *,
    small_kernel_us: float = 25.0,
    max_gap_us: float = 50.0,
    min_burst_len: int = 3,
    top_n: int = 10,
) -> dict[str, Any]:
    """Scan same-stream conversion chains, small-kernel bursts, and recurring pairs."""
    by_rank_stream: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for ev in events:
        if ev.get("activity", "device") != "device" or ev.get("kind") == "logical_op":
            continue
        rk = str(ev.get("rank_key", "unknown:unknown"))
        sid = str(ev.get("stream_id", "unknown"))
        if sid == "unknown":
            continue
        by_rank_stream.setdefault((rk, sid), []).append(ev)

    small_ns = int(small_kernel_us * 1000)
    gap_ns = int(max_gap_us * 1000)
    conv_gap_ns = int(max(max_gap_us, 100.0) * 1000)

    # Scan per rank (select first/representative rank for detailed lists, aggregate counts globally)
    ranks = sorted({rk for rk, _ in by_rank_stream})
    per_rank: dict[str, dict[str, Any]] = {}
    for rk in ranks:
        conv_chains = []
        small_bursts = []
        ngrams: dict[tuple[str, ...], dict[str, Any]] = {}
        stream_keys = sorted(sid for r, sid in by_rank_stream if r == rk)
        for sid in stream_keys:
            seq = sorted(by_rank_stream[(rk, sid)], key=lambda e: (e["start_ns"], e["end_ns"]))
            n = len(seq)
            # 1. Conversion / Cast chains (same stream, consecutive or sandwich with <=1 short op)
            i = 0
            while i < n:
                op_t = (seq[i].get("pmu") or {}).get("op_type", "")
                if _is_conversion(str(seq[i].get("name", "")), str(op_t)):
                    chain = [seq[i]]
                    j = i + 1
                    while j < n:
                        gap = seq[j]["start_ns"] - chain[-1]["end_ns"]
                        if gap > conv_gap_ns:
                            break
                        jt = (seq[j].get("pmu") or {}).get("op_type", "")
                        jdur = seq[j]["end_ns"] - seq[j]["start_ns"]
                        if _is_conversion(str(seq[j].get("name", "")), str(jt)):
                            chain.append(seq[j]); j += 1
                        elif jdur <= small_ns and j + 1 < n and _is_conversion(str(seq[j + 1].get("name", "")), str((seq[j + 1].get("pmu") or {}).get("op_type", ""))) and (seq[j + 1]["start_ns"] - seq[j]["end_ns"]) <= conv_gap_ns:
                            chain.append(seq[j]); chain.append(seq[j + 1]); j += 2
                        else:
                            break
                    if len(chain) >= 2:
                        dur = sum(e["end_ns"] - e["start_ns"] for e in chain)
                        conv_chains.append({
                            "stream_id": sid, "length": len(chain), "duration_ns": dur, "duration_ms": _ms(dur),
                            "names": [str(e.get("name", "unknown")) for e in chain[:6]],
                            "start_ns": chain[0]["start_ns"], "end_ns": chain[-1]["end_ns"],
                            "verification_state": "unverified",
                        })
                    i = j
                else:
                    i += 1

            # 2. Small-kernel bursts (>= min_burst_len consecutive kernels <= small_ns with gap <= gap_ns)
            i = 0
            while i < n:
                if (seq[i]["end_ns"] - seq[i]["start_ns"]) <= small_ns and seq[i].get("kind") == "compute":
                    burst = [seq[i]]
                    j = i + 1
                    while j < n:
                        gap = seq[j]["start_ns"] - burst[-1]["end_ns"]
                        dur = seq[j]["end_ns"] - seq[j]["start_ns"]
                        if dur <= small_ns and seq[j].get("kind") == "compute" and gap <= gap_ns:
                            burst.append(seq[j]); j += 1
                        else:
                            break
                    if len(burst) >= min_burst_len:
                        kdur = sum(e["end_ns"] - e["start_ns"] for e in burst)
                        span = burst[-1]["end_ns"] - burst[0]["start_ns"]
                        small_bursts.append({
                            "stream_id": sid, "length": len(burst),
                            "kernel_duration_ns": kdur, "kernel_duration_ms": _ms(kdur),
                            "span_ms": _ms(span),
                            "signature": " -> ".join(str(e.get("name", "unknown")) for e in burst[:5]) + (" -> ..." if len(burst) > 5 else ""),
                            "start_ns": burst[0]["start_ns"],
                        })
                    i = j
                else:
                    i += 1

            # 3. Same-stream adjacent 2-grams (only when tightly adjacent <= conv_gap_ns)
            for idx in range(n - 1):
                a, b = seq[idx], seq[idx + 1]
                if a.get("kind") != "compute" or b.get("kind") != "compute":
                    continue
                if b["start_ns"] - a["end_ns"] > conv_gap_ns:
                    continue
                sig = (str(a.get("name", "unknown")), str(b.get("name", "unknown")))
                dur = (a["end_ns"] - a["start_ns"]) + (b["end_ns"] - b["start_ns"])
                bucket = ngrams.setdefault(sig, {"sequence": list(sig), "stream_ids": set(), "count": 0, "duration_ns": 0})
                bucket["count"] += 1
                bucket["duration_ns"] += dur
                bucket["stream_ids"].add(sid)

        conv_chains.sort(key=lambda x: -x["duration_ns"])
        small_bursts.sort(key=lambda x: (-x["length"], -x["kernel_duration_ns"]))
        top_pairs = []
        for b in sorted(ngrams.values(), key=lambda x: (-x["duration_ns"], -x["count"])):
            if b["count"] >= 2:
                top_pairs.append({
                    "sequence": b["sequence"], "count": b["count"],
                    "duration_ms": _ms(b["duration_ns"]), "streams": sorted(b["stream_ids"]),
                })
                if len(top_pairs) >= top_n:
                    break

        per_rank[rk] = {
            "rank_key": rk,
            "conversion_chain_count": len(conv_chains),
            "conversion_chain_total_ms": _ms(sum(c["duration_ns"] for c in conv_chains)),
            "top_conversion_chains": conv_chains[:top_n],
            "small_burst_count": len(small_bursts),
            "small_burst_kernels_total": sum(b["length"] for b in small_bursts),
            "small_burst_total_ms": _ms(sum(b["kernel_duration_ns"] for b in small_bursts)),
            "max_burst_length": max((b["length"] for b in small_bursts), default=0),
            "top_small_bursts": small_bursts[:top_n],
            "top_same_stream_pairs": top_pairs,
        }

    return {
        "thresholds": {"small_kernel_us": small_kernel_us, "max_gap_us": max_gap_us, "min_burst_len": min_burst_len},
        "note": "Same-stream temporal adjacency candidates only; tensor-level dependency/redundancy is not proven without address/graph edges.",
        "by_rank": per_rank,
    }


def _classify_event_regime(ev: dict[str, Any]) -> str | None:
    if ev.get("kind") != "compute":
        return None
    name = str(ev.get("name", "")).lower()
    m = _first_dim(str(ev.get("shape", "")))
    if "increflashattention" in name or ("pagedattention" in name and m is not None and m <= 8):
        return "decode_likely"
    if "promptflashattention" in name or ("flashattention" in name and "chunk" in name):
        return "chunked_prefill_likely" if (m is None or m >= 64) else "decode_likely"
    if "flashattention" in name and m is not None:
        return "prefill_likely" if m >= 64 else ("decode_likely" if m <= 8 else None)
    if any(k in name for k in ("quantmatmul", "groupquantgemm", "matmul")) and m is not None:
        if m >= 128:
            return "prefill_or_large_m"
        if m <= 8:
            return "decode_or_small_m"
    return None


def segment_timeline(events: list[dict[str, Any]], max_segments: int = 24) -> dict[str, Any]:
    """Produce conservative candidate segments (explicit steps first, then heuristic M/attention regimes)."""
    ranks = sorted({str(e.get("rank_key", "unknown:unknown")) for e in events if e.get("activity", "device") == "device"})
    if not ranks:
        return {"rank_key": None, "method": "none", "candidate_segments": [], "verified": False}
    rk = ranks[0]
    dev = sorted(
        [e for e in events if str(e.get("rank_key")) == rk and e.get("activity", "device") == "device" and e.get("kind") != "logical_op"],
        key=lambda e: (e["start_ns"], e["end_ns"]),
    )
    if not dev:
        return {"rank_key": rk, "method": "none", "candidate_segments": [], "verified": False}

    # Tier 1: multiple explicit steps
    steps = sorted({str(e.get("step")) for e in dev if e.get("step") not in (None, "", "unknown")})
    if len(steps) >= 2:
        segs = []
        for idx, st in enumerate(steps[:max_segments], 1):
            rows = [e for e in dev if str(e.get("step")) == st]
            regimes = [r for r in (_classify_event_regime(e) for e in rows) if r]
            dom = max(set(regimes), key=regimes.count) if regimes else "unknown"
            segs.append({
                "segment_id": f"step-{st}", "source": "explicit_step", "regime": dom,
                "start_ns": rows[0]["start_ns"], "end_ns": max(e["end_ns"] for e in rows),
                "duration_ms": _ms(max(e["end_ns"] for e in rows) - rows[0]["start_ns"]),
                "event_count": len(rows), "verified": False,
            })
        return {"rank_key": rk, "method": "explicit_steps_with_regime_hint", "candidate_segments": segs, "verified": False}

    # Tier 2: heuristic regime transitions within a single step / unstepped trace
    # Smooth out rapid per-layer alternation by collapsing runs of identical regime, or
    # reporting interleaved mixed regime when transitions exceed max_segments.
    labeled = [(e, _classify_event_regime(e)) for e in dev]
    labeled = [(e, r) for e, r in labeled if r is not None]
    if not labeled:
        return {"rank_key": rk, "method": "no_regime_markers", "candidate_segments": [], "verified": False}

    runs = []
    cur_reg = labeled[0][1]
    cur_start = labeled[0][0]["start_ns"]
    cur_end = labeled[0][0]["end_ns"]
    cur_cnt = 1
    for ev, reg in labeled[1:]:
        if reg == cur_reg:
            cur_end = max(cur_end, ev["end_ns"])
            cur_cnt += 1
        else:
            runs.append({"regime": cur_reg, "start_ns": cur_start, "end_ns": cur_end, "event_count": cur_cnt})
            cur_reg, cur_start, cur_end, cur_cnt = reg, ev["start_ns"], ev["end_ns"], 1
    runs.append({"regime": cur_reg, "start_ns": cur_start, "end_ns": cur_end, "event_count": cur_cnt})

    if len(runs) > max_segments:
        # Interleaved per-layer alternation (e.g. M=1024 MoE + M=8/128 GEMM inside each transformer layer):
        # report as one interleaved mixed segment with regime breakdown rather than noisy micro-slices.
        counts: dict[str, int] = {}
        for _, reg in labeled:
            counts[reg] = counts.get(reg, 0) + 1
        return {
            "rank_key": rk,
            "method": "interleaved_within_layers",
            "verified": False,
            "note": f"Detected {len(runs)} fine-grained regime alternations within layers; treated as one mixed/chunked window rather than discrete Prefill/Decode phases.",
            "regime_event_counts": counts,
            "candidate_segments": [{
                "segment_id": "seg-1", "source": "heuristic_interleaved",
                "regime": "mixed_or_chunked_interleaved",
                "start_ns": dev[0]["start_ns"], "end_ns": max(e["end_ns"] for e in dev),
                "duration_ms": _ms(max(e["end_ns"] for e in dev) - dev[0]["start_ns"]),
                "event_count": len(dev), "verified": False,
            }],
        }

    segs = [
        {
            "segment_id": f"seg-{i}", "source": "heuristic_regime", "regime": r["regime"],
            "start_ns": r["start_ns"], "end_ns": r["end_ns"],
            "duration_ms": _ms(r["end_ns"] - r["start_ns"]),
            "event_count": r["event_count"], "verified": False,
        }
        for i, r in enumerate(runs, 1)
    ]
    return {"rank_key": rk, "method": "heuristic_regime_transitions", "candidate_segments": segs, "verified": False}


def _is_hccl_schedule_name(name: str, op_type: str = "") -> bool:
    text = f"{name} {op_type}".lower()
    return any(k in text for k in ("hcom", "hccl", "notify_wait", "rdma_send", "reduce_inline", "memcpy_async"))


def scan_compute_diagnostics(events: list[dict[str, Any]], *, top_n: int = 10) -> dict[str, Any]:
    """Scan AICPU/float64 fallbacks, Cast/TransData storms, dynamic shapes, low blockDim, and MTE2-bound hints."""
    dev = [e for e in events if e.get("activity", "device") == "device" and e.get("kind") != "logical_op"]
    if not dev:
        return {"by_rank": {}}

    by_rank: dict[str, list[dict[str, Any]]] = {}
    for ev in dev:
        by_rank.setdefault(str(ev.get("rank_key", "unknown:unknown")), []).append(ev)

    out: dict[str, Any] = {}
    for rk, rows in sorted(by_rank.items()):
        total_compute_ns = 0
        aicpu_ops: dict[str, dict[str, Any]] = {}
        hccl_aicpu_ops: dict[str, dict[str, Any]] = {}
        double_ops: dict[str, dict[str, Any]] = {}
        low_bdim: dict[str, dict[str, Any]] = {}
        mte_heavy: dict[str, dict[str, Any]] = {}
        shapes_by_op: dict[str, dict[str, Any]] = {}
        cast_count = 0
        cast_ns = 0

        for ev in rows:
            if ev.get("kind") == "communication":
                continue
            dur = max(0, int(ev["end_ns"]) - int(ev["start_ns"]))
            name = str(ev.get("name", "unknown"))
            pmu = ev.get("pmu") or {}
            core = str(pmu.get("core") or "").upper()
            op_type = str(pmu.get("op_type") or "")
            dtype = str(ev.get("dtype") or "").upper()
            shape = str(ev.get("shape") or "unknown").strip()
            if ev.get("kind") == "compute":
                total_compute_ns += dur
            if _is_conversion(name, op_type):
                cast_count += 1
                cast_ns += dur

            if "AICPU" in core or "AI_CPU" in core:
                target = hccl_aicpu_ops if _is_hccl_schedule_name(name, op_type) else aicpu_ops
                b = target.setdefault(name, {"name": name, "count": 0, "duration_ns": 0})
                b["count"] += 1; b["duration_ns"] += dur
            if any(dt in dtype for dt in ("FLOAT64", "DOUBLE")):
                b = double_ops.setdefault(name, {"name": name, "dtype": dtype[:40], "count": 0, "duration_ns": 0})
                b["count"] += 1; b["duration_ns"] += dur

            if shape not in ("", "unknown", "N/A"):
                sb = shapes_by_op.setdefault(name, {"name": name, "shapes": set(), "count": 0, "duration_ns": 0})
                sb["shapes"].add(shape)
                sb["count"] += 1; sb["duration_ns"] += dur

            bdim = pmu.get("block_dim")
            if isinstance(bdim, (int, float)) and 0 < bdim < 8 and ("AICORE" in core or "AI_CORE" in core or "CUBE" in core or "VECTOR" in core):
                b = low_bdim.setdefault(name, {"name": name, "min_block_dim": int(bdim), "count": 0, "duration_ns": 0})
                b["min_block_dim"] = min(b["min_block_dim"], int(bdim))
                b["count"] += 1; b["duration_ns"] += dur

            mte2 = pmu.get("aic_mte2_ratio")
            mac = pmu.get("aic_mac_ratio")
            if isinstance(mte2, (int, float)) and mte2 >= 0.70 and (not isinstance(mac, (int, float)) or mac <= 0.30):
                b = mte_heavy.setdefault(name, {"name": name, "count": 0, "duration_ns": 0, "mte2_w": 0.0})
                b["count"] += 1; b["duration_ns"] += dur; b["mte2_w"] += float(mte2) * dur

        def finalize_list(bucket_map: dict[str, dict[str, Any]], extra_fn=None) -> list[dict[str, Any]]:
            items = []
            for b in sorted(bucket_map.values(), key=lambda x: (-x["duration_ns"], -x["count"]))[:top_n]:
                row = {**b, "duration_ms": _ms(b.pop("duration_ns"))}
                if extra_fn:
                    extra_fn(row)
                items.append(row)
            return items

        dyn_shapes = []
        for sb in sorted(shapes_by_op.values(), key=lambda x: (-len(x["shapes"]), -x["duration_ns"])):
            if len(sb["shapes"]) >= 4:
                dyn_shapes.append({
                    "name": sb["name"], "distinct_shapes": len(sb["shapes"]),
                    "count": sb["count"], "duration_ms": _ms(sb["duration_ns"]),
                })
                if len(dyn_shapes) >= top_n:
                    break

        mte_items = finalize_list(mte_heavy)
        for it in mte_items:
            dur_ns = it["duration_ms"] * 1_000_000.0
            it["avg_aic_mte2_ratio"] = round(it.pop("mte2_w") / dur_ns, 4) if dur_ns > 0 else None

        cast_share = round(cast_ns * 100.0 / total_compute_ns, 2) if total_compute_ns > 0 else 0.0
        out[rk] = {
            "rank_key": rk,
            "aicpu_fallbacks": finalize_list(aicpu_ops),
            "hccl_schedule_aicpu_count": sum(v["count"] for v in hccl_aicpu_ops.values()),
            "double_dtype_fallbacks": finalize_list(double_ops),
            "dynamic_shape_candidates": dyn_shapes,
            "low_block_dim_ops": finalize_list(low_bdim),
            "mte2_bound_hints": mte_items,
            "cast_transdata_storm": {
                "count": cast_count,
                "duration_ms": _ms(cast_ns),
                "share_of_compute_pct": cast_share,
                "triggered": cast_count >= 4 or (cast_count >= 2 and cast_share >= 15.0),
            },
            "verification_state": "unverified",
        }
    return {"by_rank": out}
