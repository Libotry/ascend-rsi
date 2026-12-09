"""Semantic block classification and hierarchical E2E -> Stage -> Steady-State Step breakdown.

Invariants:
- Pure Python stdlib, read-only SQLite (WAL/sidecar rejection + query_only + authorizer).
- Never fabricates step boundaries, warmup labels, or framework facts; heuristic
  framework/phase hints are explicitly labeled as unverified hints.
- Conserves total device activity across disjoint semantic blocks (100% check).
- Separates warmup/prefill outliers transparently with explicit `warmup_reason`
  only when >= 3 steps are observed.
"""
from __future__ import annotations

import math
from pathlib import Path
import re
import sqlite3
from typing import Any

from .clock_phase import infer_phase_hints
from .engine import _check_path, _check_sqlite_readonly, _float_or_none, _norm, _quote
from .intervals import distribution, union_length

_STAGE_ANCHOR_KEYWORDS = (
    "forward",
    "prefill",
    "decode",
    "prepare_inputs",
    "sample",
    "backward",
    "optimizer",
    "dataloader",
    "actor_update",
    "actor_compute_log_prob",
    "ref_compute_log_prob",
    "rollout",
    "train_batch",
)


def _ms(ns: int | float | None) -> float | None:
    return None if ns is None else round(float(ns) / 1_000_000.0, 4)


def classify_semantic_block(event: dict[str, Any]) -> str:
    """Map one device kernel event deterministically to a disjoint semantic block."""
    kind = str(event.get("kind") or "unknown").lower()
    name = str(event.get("name") or "")
    op_type = str((event.get("pmu") or {}).get("op_type") or "")
    text = f"{name} {op_type}".lower()

    if kind == "fused" or any(k in text for k in ("moedistribute", "alltoallmatmul", "matmulallreduce", "fused_comm")):
        return "moe_fused_comm"
    if kind == "communication" or any(
        k in text for k in ("hcom_", "hccl", "allreduce", "all_reduce", "allgather", "all_gather", "reducescatter", "reduce_scatter", "alltoall", "all_to_all", "broadcast")
    ):
        return "communication"
    if kind == "sync" or any(k in text for k in ("event_record", "event_wait", "record_event", "wait_event", "synchronize")):
        return "sync_event"
    if any(
        k in text for k in (
            "flashattention", "promptflashattention", "increflashattention", "pagedattention",
            "fusedinferattentionscore", "attention", "mla", "rope", "rotary", "kvcache",
            "reshapeandcache", "swapblocks", "copyblocks",
        )
    ):
        return "attention"
    if any(k in text for k in ("moe", "groupedmatmul", "groupquantgemm", "gating", "topk", "routing", "unpermute")):
        return "moe_compute"
    if any(k in text for k in ("matmul", "gemm", "linear", "swiglu", "geglu", "silu", "gelu", "fastgelu", "biasadd")):
        return "mlp_gemm"
    if any(k in text for k in ("rmsnorm", "layernorm", "batchnorm", "groupnorm", "norm")):
        return "norm"
    if any(k in text for k in ("cast", "transdata", "transpose", "permute", "contiguous", "reformat", "pad", "slice", "concat", "split", "gather", "scatter")):
        return "layout_cast"
    if any(k in text for k in ("add", "mul", "sub", "div", "fill", "zeros", "ones", "copy", "memcpy", "memset", "clamp", "where", "argmax", "softmax", "reduce", "elem")):
        return "elementwise_memory"
    return "other"


def classify_execution_engine(event: dict[str, Any]) -> str:
    """Classify event execution engine from PMU core or semantic kind."""
    pmu = event.get("pmu") or {}
    core = str(pmu.get("core") or "").strip().upper()
    if core:
        return core
    kind = str(event.get("kind") or "unknown").lower()
    if kind == "communication":
        return "HCCL"
    if kind == "sync":
        return "SYNC"
    return "UNKNOWN"


def summarize_semantic_blocks(
    events: list[dict[str, Any]],
    *,
    start_ns: int | None = None,
    end_ns: int | None = None,
) -> dict[str, Any]:
    """Summarize disjoint semantic blocks and execution engines with conservation check."""
    by_block: dict[str, dict[str, Any]] = {}
    by_engine: dict[str, dict[str, Any]] = {}
    all_intervals: list[tuple[int, int]] = []
    total_activity_ns = 0

    for ev in events:
        if ev.get("activity", "device") != "device" or ev.get("kind") == "logical_op":
            continue
        a = int(ev["start_ns"])
        b = int(ev["end_ns"])
        if start_ns is not None and end_ns is not None:
            if b <= start_ns or a >= end_ns:
                continue
            a = max(a, start_ns)
            b = min(b, end_ns)
        dur = max(0, b - a)
        all_intervals.append((a, b))
        total_activity_ns += dur

        blk = classify_semantic_block(ev)
        bb = by_block.setdefault(blk, {
            "block": blk, "kernel_count": 0, "activity_sum_ns": 0,
            "intervals": [], "ops": {},
        })
        bb["kernel_count"] += 1
        bb["activity_sum_ns"] += dur
        bb["intervals"].append((a, b))
        op_name = str(ev.get("name") or "unknown")
        bb["ops"][op_name] = bb["ops"].get(op_name, 0) + dur

        eng = classify_execution_engine(ev)
        eb = by_engine.setdefault(eng, {"engine": eng, "kernel_count": 0, "activity_sum_ns": 0, "intervals": []})
        eb["kernel_count"] += 1
        eb["activity_sum_ns"] += dur
        eb["intervals"].append((a, b))

    blocks_out = []
    sum_block_activity_ns = 0
    for b in sorted(by_block.values(), key=lambda x: (-x["activity_sum_ns"], x["block"])):
        act_ns = b["activity_sum_ns"]
        sum_block_activity_ns += act_ns
        ubusy_ns = union_length(b["intervals"])
        top_ops = [
            {"name": nm, "activity_sum_ms": _ms(dns)}
            for nm, dns in sorted(b["ops"].items(), key=lambda kv: (-kv[1], kv[0]))[:3]
        ]
        blocks_out.append({
            "block": b["block"],
            "kernel_count": b["kernel_count"],
            "activity_sum_ns": act_ns,
            "activity_sum_ms": _ms(act_ns),
            "union_busy_ns": ubusy_ns,
            "union_busy_ms": _ms(ubusy_ns),
            "activity_share_pct": round(act_ns * 100.0 / total_activity_ns, 2) if total_activity_ns > 0 else 0.0,
            "top_ops": top_ops,
        })

    engines_out = []
    for e in sorted(by_engine.values(), key=lambda x: (-x["activity_sum_ns"], x["engine"])):
        act_ns = e["activity_sum_ns"]
        ubusy_ns = union_length(e["intervals"])
        engines_out.append({
            "engine": e["engine"],
            "kernel_count": e["kernel_count"],
            "activity_sum_ms": _ms(act_ns),
            "union_busy_ms": _ms(ubusy_ns),
            "activity_share_pct": round(act_ns * 100.0 / total_activity_ns, 2) if total_activity_ns > 0 else 0.0,
        })

    device_busy_union_ns = union_length(all_intervals) if all_intervals else 0
    return {
        "blocks": blocks_out,
        "execution_engines": engines_out,
        "conservation": {
            "device_activity_sum_ms": _ms(total_activity_ns),
            "sum_block_activity_ms": _ms(sum_block_activity_ns),
            "device_busy_union_ms": _ms(device_busy_union_ns),
            "conserved": sum_block_activity_ns == total_activity_ns,
        },
    }


def _open_ro_sqlite(path: Path) -> sqlite3.Connection:
    _check_sqlite_readonly(path)
    con = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
    con.execute("PRAGMA query_only = ON")
    con.execute("PRAGMA trusted_schema = OFF")

    def authorizer(action, arg1, _arg2, _db, _src):
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_PRAGMA and str(arg1).lower() in ("table_info", "query_only", "trusted_schema"):
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    con.set_authorizer(authorizer)
    return con


def extract_sqlite_stage_markers(
    db_path: Path,
    *,
    rank_key: str,
    max_rows: int = 200_000,
) -> dict[str, Any]:
    """Read optional STEP_TIME, MSTX_EVENTS, and PYTORCH_API stage/step anchors from SQLite."""
    path = _check_path(db_path)
    con: sqlite3.Connection | None = None
    step_ranges: list[dict[str, Any]] = []
    mstx_ranges: list[dict[str, Any]] = []
    api_ranges: list[dict[str, Any]] = []
    framework_signals: list[str] = []
    try:
        con = _open_ro_sqlite(path)
        tables = {r[0].upper(): r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}

        def cols(tname: str) -> dict[str, str]:
            return {r[1].lower(): r[1] for r in con.execute(f"PRAGMA table_info({_quote(tname)})")}

        def pick(cmap: dict[str, str], *names: str) -> str | None:
            for n in names:
                if n.lower() in cmap:
                    return cmap[n.lower()]
            return None

        strings: dict[int, str] = {}
        if "STRING_IDS" in tables:
            sc = cols(tables["STRING_IDS"])
            if "id" in sc and "value" in sc:
                for sid, sval in con.execute(f"SELECT {_quote(sc['id'])}, {_quote(sc['value'])} FROM {_quote(tables['STRING_IDS'])} LIMIT ?", (max_rows,)):
                    if isinstance(sid, int) and sval is not None:
                        strings[sid] = str(sval)

        def decode(val: Any) -> str:
            if isinstance(val, int) and val in strings:
                return strings[val]
            return "unknown" if val is None else str(val)

        for val in strings.values():
            low = val.lower()
            if "vllm" in low or "pagedattention" in low or "increflashattention" in low:
                if "vllm-ascend" not in framework_signals:
                    framework_signals.append("vllm-ascend")
            if any(k in low for k in ("actor_update", "actor_compute_log_prob", "ref_compute_log_prob")):
                if "verl" not in framework_signals:
                    framework_signals.append("verl")
            if "sglang" in low and "sglang" not in framework_signals:
                framework_signals.append("sglang")

        if "STEP_TIME" in tables:
            stc = cols(tables["STEP_TIME"])
            c_id = pick(stc, "id", "stepId", "step_id")
            c_s = pick(stc, "startNs", "start_ns")
            c_e = pick(stc, "endNs", "end_ns")
            if c_s and c_e:
                sel = [_quote(c_id) if c_id else "rowid", _quote(c_s), _quote(c_e)]
                for sid, s_ns, e_ns in con.execute(f"SELECT {', '.join(sel)} FROM {_quote(tables['STEP_TIME'])} ORDER BY {_quote(c_s)} LIMIT ?", (max_rows,)):
                    if isinstance(s_ns, int) and isinstance(e_ns, int) and e_ns > s_ns:
                        step_ranges.append({"step_id": str(sid), "start_ns": s_ns, "end_ns": e_ns, "source": "STEP_TIME"})

        def read_named_ranges(tkey: str, target_list: list[dict[str, Any]], src_label: str) -> None:
            if tkey not in tables:
                return
            tc = cols(tables[tkey])
            c_nm = pick(tc, "name", "message", "eventName")
            c_s = pick(tc, "startNs", "start_ns")
            c_e = pick(tc, "endNs", "end_ns")
            if not c_nm or not c_s or not c_e:
                return
            for nm_raw, s_ns, e_ns in con.execute(
                f"SELECT {_quote(c_nm)}, {_quote(c_s)}, {_quote(c_e)} FROM {_quote(tables[tkey])} ORDER BY {_quote(c_s)} LIMIT ?",
                (max_rows,),
            ):
                if not isinstance(s_ns, int) or not isinstance(e_ns, int) or e_ns <= s_ns:
                    continue
                nm = decode(nm_raw)
                low = nm.lower()
                if low.startswith("profilerstep#"):
                    step_num = nm.split("#", 1)[1].strip()
                    step_ranges.append({"step_id": step_num, "start_ns": s_ns, "end_ns": e_ns, "source": src_label})
                elif src_label == "MSTX_EVENTS" or any(k in low for k in _STAGE_ANCHOR_KEYWORDS):
                    target_list.append({"name": nm, "start_ns": s_ns, "end_ns": e_ns, "source": src_label})

        read_named_ranges("MSTX_EVENTS", mstx_ranges, "MSTX_EVENTS")
        read_named_ranges("PYTORCH_API", api_ranges, "PYTORCH_API")
    except sqlite3.Error:
        return {"rank_key": rank_key, "step_ranges": [], "mstx_ranges": [], "api_ranges": [], "framework_signals": []}
    finally:
        if con is not None:
            con.close()

    return {
        "rank_key": rank_key,
        "step_ranges": step_ranges,
        "mstx_ranges": mstx_ranges,
        "api_ranges": api_ranges,
        "framework_signals": framework_signals,
    }


def _infer_framework_hint(events: list[dict[str, Any]], sqlite_markers: dict[str, Any] | None) -> dict[str, Any]:
    sigs = list((sqlite_markers or {}).get("framework_signals") or [])
    for ev in events[:2000]:
        low = str(ev.get("name") or "").lower()
        if any(k in low for k in ("pagedattention", "increflashattention", "reshapeandcache", "vllm")):
            if "vllm-ascend" not in sigs:
                sigs.append("vllm-ascend")
        elif "backward" in low or "optimizer" in low:
            if "training" not in sigs:
                sigs.append("training")
    if "verl" in sigs:
        return {"framework": "verl", "task_type": "rl", "confidence": "heuristic_hint"}
    if "sglang" in sigs:
        return {"framework": "sglang", "task_type": "inference", "confidence": "heuristic_hint"}
    if "vllm-ascend" in sigs:
        return {"framework": "vllm-ascend", "task_type": "inference", "confidence": "heuristic_hint"}
    if "training" in sigs:
        return {"framework": "training_generic", "task_type": "train", "confidence": "heuristic_hint"}
    return {"framework": "unknown", "task_type": "unknown", "confidence": "unknown"}


def _summarize_named_stages(ranges: list[dict[str, Any]], span_ns: int, source_label: str) -> dict[str, Any]:
    by_name: dict[str, dict[str, Any]] = {}
    for r in ranges:
        nm = str(r["name"])
        dur = max(0, int(r["end_ns"]) - int(r["start_ns"]))
        b = by_name.setdefault(nm, {"stage": nm, "count": 0, "durations_ns": [], "intervals": []})
        b["count"] += 1
        b["durations_ns"].append(dur)
        b["intervals"].append((int(r["start_ns"]), int(r["end_ns"])))
    stages = []
    for b in sorted(by_name.values(), key=lambda x: (-sum(x["durations_ns"]), x["stage"]))[:20]:
        durs = b["durations_ns"]
        tot = sum(durs)
        dist = distribution(durs)
        ubusy = union_length(b["intervals"])
        stages.append({
            "stage": b["stage"],
            "count": b["count"],
            "total_ms": _ms(tot),
            "union_ms": _ms(ubusy),
            "mean_ms": _ms(tot / len(durs)),
            "p50_ms": _ms(dist["p50_ns"]),
            "max_ms": _ms(dist["max_ns"]),
            "share_of_span_pct": round(ubusy * 100.0 / span_ns, 2) if span_ns > 0 else None,
        })
    return {"source": source_label, "stages": stages}


def _compute_step_metrics(step_id: str, source: str, evs: list[dict[str, Any]], start_ns: int | None = None, end_ns: int | None = None) -> dict[str, Any]:
    s_ns = start_ns if start_ns is not None else min(e["start_ns"] for e in evs)
    e_ns = end_ns if end_ns is not None else max(e["end_ns"] for e in evs)
    wall_ns = max(0, e_ns - s_ns)
    dev_iv = [(max(s_ns, e["start_ns"]), min(e_ns, e["end_ns"])) for e in evs if e["end_ns"] > s_ns and e["start_ns"] < e_ns]
    comp_iv = [(max(s_ns, e["start_ns"]), min(e_ns, e["end_ns"])) for e in evs if e.get("kind") == "compute" and e["end_ns"] > s_ns and e["start_ns"] < e_ns]
    comm_iv = [(max(s_ns, e["start_ns"]), min(e_ns, e["end_ns"])) for e in evs if e.get("kind") == "communication" and e["end_ns"] > s_ns and e["start_ns"] < e_ns]
    busy_ns = union_length(dev_iv)
    comp_ns = union_length(comp_iv)
    comm_ns = union_length(comm_iv)
    free_ns = max(0, wall_ns - busy_ns)
    phase = infer_phase_hints([
        {"kind": e.get("kind"), "name": e.get("name"), "shape": e.get("shape")}
        for e in evs[:500]
    ]).get("inferred_phase", "unknown")
    return {
        "step_id": step_id,
        "source": source,
        "start_ns": s_ns,
        "end_ns": e_ns,
        "wall_ms": _ms(wall_ns),
        "busy_ms": _ms(busy_ns),
        "compute_ms": _ms(comp_ns),
        "comm_ms": _ms(comm_ns),
        "free_ms": _ms(free_ns),
        "event_count": len(evs),
        "phase_hint": phase,
    }


def _classify_warmup_and_steady(steps: list[dict[str, Any]]) -> dict[str, Any]:
    if not steps:
        return {"step_count": 0, "steady_state_available": False, "reason": "no_steps", "steps": [], "warmup_steps": [], "anomalies": []}
    if len(steps) < 3:
        return {
            "step_count": len(steps),
            "steady_state_available": False,
            "reason": "fewer_than_3_steps",
            "steps": [{**s, "role": "observed", "warmup_reason": None} for s in steps],
            "warmup_steps": [],
            "anomalies": [],
        }

    # Baseline median from steps excluding the very first step to avoid capture/prefill bias.
    tail_walls = sorted(float(s["wall_ms"]) for s in steps[1:] if s.get("wall_ms") is not None)
    cand_med = tail_walls[len(tail_walls) // 2] if tail_walls else 0.0
    later_decode = sum(1 for s in steps[1:] if "decode" in str(s.get("phase_hint", "")))

    annotated = []
    warmup_steps = []
    steady_steps = []
    for idx, s in enumerate(steps):
        w = float(s.get("wall_ms") or 0.0)
        ph = str(s.get("phase_hint") or "unknown")
        w_reason = None
        if idx < 2 and cand_med > 0 and w > cand_med * 1.5:
            w_reason = "early_step_graph_capture_or_compile_outlier"
        elif idx == 0 and "prefill" in ph and later_decode >= 2:
            w_reason = "leading_prefill_step_excluded_from_decode_steady"
        role = "warmup" if w_reason else "steady"
        row = {**s, "role": role, "warmup_reason": w_reason}
        annotated.append(row)
        if w_reason:
            warmup_steps.append(row)
        else:
            steady_steps.append(row)

    if not steady_steps:
        steady_steps = annotated

    walls_ns = [int(round(float(s["wall_ms"]) * 1_000_000.0)) for s in steady_steps if s.get("wall_ms") is not None]
    dist = distribution(walls_ns)
    walls_ms = [float(s["wall_ms"]) for s in steady_steps if s.get("wall_ms") is not None]
    mean_ms = sum(walls_ms) / len(walls_ms) if walls_ms else 0.0
    var_ms = sum((x - mean_ms) ** 2 for x in walls_ms) / len(walls_ms) if walls_ms else 0.0
    std_ms = math.sqrt(var_ms)
    cv_pct = round(std_ms * 100.0 / mean_ms, 2) if mean_ms > 0 else 0.0
    p50_ms = float(_ms(dist["p50_ns"]) or mean_ms)

    anomalies = []
    for s in steady_steps:
        w = float(s.get("wall_ms") or 0.0)
        if p50_ms > 0 and w > p50_ms * 2.0:
            anomalies.append({
                "step_id": s["step_id"],
                "wall_ms": w,
                "p50_ms": p50_ms,
                "reason": "late_step_jitter_outlier",
            })

    def avg_field(key: str) -> float | None:
        vals = [float(s[key]) for s in steady_steps if s.get(key) is not None]
        return round(sum(vals) / len(vals), 4) if vals else None

    return {
        "step_count": len(annotated),
        "steady_state_available": True,
        "warmup_step_count": len(warmup_steps),
        "steady_step_count": len(steady_steps),
        "warmup_steps": [{"step_id": w["step_id"], "wall_ms": w["wall_ms"], "warmup_reason": w["warmup_reason"]} for w in warmup_steps],
        "steady_state_stats": {
            "mean_ms": round(mean_ms, 4),
            "min_ms": round(min(walls_ms), 4) if walls_ms else None,
            "p50_ms": _ms(dist["p50_ns"]),
            "p90_ms": _ms(dist["p90_ns"]),
            "p99_ms": _ms(dist["p99_ns"]),
            "max_ms": round(max(walls_ms), 4) if walls_ms else None,
            "std_dev_ms": round(std_ms, 4),
            "cv_pct": cv_pct,
            "compute_mean_ms": avg_field("compute_ms"),
            "comm_mean_ms": avg_field("comm_ms"),
            "free_mean_ms": avg_field("free_ms"),
        },
        "anomalies": anomalies,
        "steps": annotated,
    }


def _step_sort_key(step_id: str) -> tuple[int, Any]:
    try:
        return (0, int(step_id))
    except ValueError:
        return (1, str(step_id))


def build_hierarchical_breakdown(
    events: list[dict[str, Any]],
    *,
    summary_rows: list[dict[str, Any]] | None = None,
    ancillary: dict[str, Any] | None = None,
    sqlite_markers_by_rank: dict[str, dict[str, Any]] | None = None,
    anchor: str | None = None,
) -> dict[str, Any]:
    """Build End-to-End -> Stage -> Steady-State Step breakdown across available ranks."""
    ancillary = ancillary or {}
    sqlite_markers_by_rank = sqlite_markers_by_rank or {}
    dev_by_rank: dict[str, list[dict[str, Any]]] = {}
    for ev in events:
        if ev.get("activity", "device") != "device" or ev.get("kind") == "logical_op":
            continue
        dev_by_rank.setdefault(str(ev.get("rank_key", "unknown:unknown")), []).append(ev)

    row_by_rank = {str(r["rank_key"]): r for r in (summary_rows or []) if r.get("available")}
    stt_by_rank = {str(x["rank_key"]): x.get("rows") or [] for x in (ancillary.get("step_trace_time") or [])}
    all_ranks = sorted(set(dev_by_rank) | set(row_by_rank) | set(stt_by_rank))

    by_rank: dict[str, Any] = {}
    for rk in all_ranks:
        evs = sorted(dev_by_rank.get(rk, []), key=lambda e: (e["start_ns"], e["end_ns"]))
        markers = sqlite_markers_by_rank.get(rk) or {}
        row = row_by_rank.get(rk) or {}

        # Level 1: End-to-End & Semantic Blocks
        span_ns = int(row["observed_span_ns"]) if row.get("observed_span_ns") is not None else (
            (max(e["end_ns"] for e in evs) - min(e["start_ns"] for e in evs)) if evs else 0
        )
        sem = summarize_semantic_blocks(
            evs,
            start_ns=int(row["start_ns"]) if row.get("start_ns") is not None else None,
            end_ns=int(row["end_ns"]) if row.get("end_ns") is not None else None,
        )
        fw_hint = _infer_framework_hint(evs, markers)

        # Level 2: Stage Decomposition
        stage_info: dict[str, Any]
        mstx = markers.get("mstx_ranges") or []
        apis = markers.get("api_ranges") or []
        stt_rows = stt_by_rank.get(rk) or []
        if mstx:
            stage_info = _summarize_named_stages(mstx, span_ns, "mstx_events")
        elif apis:
            stage_info = _summarize_named_stages(apis, span_ns, "pytorch_api")
        elif stt_rows:
            stage_totals: dict[str, float] = {}
            for sr in stt_rows:
                for col in ("Preparing", "Computing", "Communication(Not Overlapped)", "Overlapped", "Free"):
                    v = _float_or_none(sr.get(col))
                    if v is not None:
                        stage_totals[col] = stage_totals.get(col, 0.0) + v
            tot_stt = sum(stage_totals.values())
            stage_info = {
                "source": "step_trace_time",
                "stages": [
                    {
                        "stage": k, "count": len(stt_rows),
                        "total_ms": round(v / 1000.0, 4),
                        "share_of_span_pct": round(v * 100.0 / tot_stt, 2) if tot_stt > 0 else None,
                    }
                    for k, v in sorted(stage_totals.items(), key=lambda kv: -kv[1])
                ],
            }
        else:
            stage_info = {
                "source": "semantic_blocks",
                "stages": [
                    {
                        "stage": b["block"], "count": b["kernel_count"],
                        "total_ms": b["activity_sum_ms"], "union_ms": b["union_busy_ms"],
                        "share_of_span_pct": b["activity_share_pct"],
                    }
                    for b in sem["blocks"]
                ],
            }

        # Level 3: Step Decomposition & Steady-State Stats
        step_entries: list[dict[str, Any]] = []
        if anchor:
            anorm = anchor.strip().lower()
            matched_ranges = [
                r for r in [*mstx, *apis]
                if anorm in str(r["name"]).lower()
            ]
            for idx, r in enumerate(matched_ranges, 1):
                s_ns, e_ns = int(r["start_ns"]), int(r["end_ns"])
                sub = [e for e in evs if e["end_ns"] > s_ns and e["start_ns"] < e_ns]
                step_entries.append(_compute_step_metrics(f"{anchor}#{idx}", f"anchor:{r['source']}", sub, s_ns, e_ns))

        if not step_entries and evs:
            by_step: dict[str, list[dict[str, Any]]] = {}
            for e in evs:
                st = str(e.get("step") or "unknown")
                if st not in ("", "unknown", "None"):
                    by_step.setdefault(st, []).append(e)
            if by_step:
                for st in sorted(by_step, key=_step_sort_key):
                    step_entries.append(_compute_step_metrics(st, "explicit_step", by_step[st]))

        if not step_entries and markers.get("step_ranges") and evs:
            for sr in markers["step_ranges"]:
                s_ns, e_ns = int(sr["start_ns"]), int(sr["end_ns"])
                sub = [e for e in evs if e["end_ns"] > s_ns and e["start_ns"] < e_ns]
                if sub:
                    step_entries.append(_compute_step_metrics(str(sr["step_id"]), str(sr["source"]), sub, s_ns, e_ns))

        if not step_entries and stt_rows:
            for idx, sr in enumerate(stt_rows, 1):
                sid = str(sr.get("Step") or idx)
                comp = _float_or_none(sr.get("Computing")) or 0.0
                comm_no = _float_or_none(sr.get("Communication(Not Overlapped)")) or 0.0
                free = _float_or_none(sr.get("Free")) or 0.0
                prep = _float_or_none(sr.get("Preparing")) or 0.0
                tot_us = comp + comm_no + free + prep
                if tot_us > 0:
                    step_entries.append({
                        "step_id": sid, "source": "step_trace_time",
                        "start_ns": None, "end_ns": None,
                        "wall_ms": round(tot_us / 1000.0, 4),
                        "busy_ms": round((comp + comm_no) / 1000.0, 4),
                        "compute_ms": round(comp / 1000.0, 4),
                        "comm_ms": round(comm_no / 1000.0, 4),
                        "free_ms": round(free / 1000.0, 4),
                        "event_count": 0, "phase_hint": "unknown",
                    })

        step_summary = _classify_warmup_and_steady(step_entries)
        steady_sem = None
        if step_summary.get("steady_state_available") and evs:
            steady_ids = {s["step_id"] for s in step_summary["steps"] if s["role"] == "steady"}
            steady_ranges = [(s["start_ns"], s["end_ns"]) for s in step_summary["steps"] if s["role"] == "steady" and s["start_ns"] is not None]
            if steady_ranges:
                steady_evs = [
                    e for e in evs
                    if str(e.get("step")) in steady_ids or any(e["end_ns"] > a and e["start_ns"] < b for a, b in steady_ranges)
                ]
                if steady_evs:
                    steady_sem = summarize_semantic_blocks(steady_evs)

        by_rank[rk] = {
            "rank_key": rk,
            "framework_hint": fw_hint,
            "end_to_end": {
                "observed_span_ms": _ms(span_ns),
                "device_busy_union_ms": _ms(row.get("device_busy_union_ns")) if row.get("device_busy_union_ns") is not None else sem["conservation"]["device_busy_union_ms"],
                "compute_union_ms": _ms(row.get("compute_union_ns")),
                "comm_union_ms": _ms(row.get("comm_union_ns")),
                "exposed_comm_ms": _ms(row.get("exposed_comm_ns")),
                "uncovered_observed_ms": _ms(row.get("uncovered_observed_ns")),
            },
            "semantic_blocks": sem,
            "stage_decomposition": stage_info,
            "step_decomposition": step_summary,
            **({"steady_semantic_blocks": steady_sem} if steady_sem else {}),
        }

    return {
        "schema_version": "va-profile-breakdown/1.0",
        "anchor_override": anchor,
        "by_rank": by_rank,
    }
