"""Bounded, stdlib-only offline memory profiling analysis for Ascend exports.

Supports:
- ASCEND_PROFILER_OUTPUT/memory_record.csv (timeline peak allocated/reserved/active & fragmentation)
- ASCEND_PROFILER_OUTPUT/operator_memory.csv (top allocating ops & unreleased/persistent allocations)
- ASCEND_PROFILER_OUTPUT/npu_module_mem.csv (module-level PTA/GE/HCCL/APP peak reserved)
- SQLite DB tables MEMORY_RECORD / NPU_OP_MEM / NPU_MODULE_MEM when present (read-only)
"""
from __future__ import annotations

import csv
import json
from pathlib import Path
import sqlite3
import struct
from typing import Any

from .engine import _check_path, _check_sqlite_readonly, _float_or_none, _norm, _quote

_SAFETENSORS_DTYPE_BYTES = {
    "F64": 8, "I64": 8, "U64": 8,
    "F32": 4, "I32": 4, "U32": 4,
    "F16": 2, "BF16": 2, "I16": 2, "U16": 2,
    "F8_E4M3": 1, "F8_E5M2": 1, "I8": 1, "U8": 1, "BOOL": 1,
}


def _parse_attr_json(raw_attr: Any) -> dict[str, Any]:
    if isinstance(raw_attr, dict):
        return raw_attr
    if not isinstance(raw_attr, str) or not raw_attr.strip().startswith("{"):
        return {}
    try:
        parsed = json.loads(raw_attr)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        return {}


def _summarize_memscope_rows(
    rows: list[dict[str, Any]],
    source: dict[str, Any],
    locator: str,
) -> dict[str, Any]:
    """Summarize msMemScope MALLOC/FREE/OOM/SNAPSHOT trace rows conservatively."""
    live: dict[str, dict[str, Any]] = {}
    malloc_count = free_count = 0
    oom_events: list[dict[str, Any]] = []
    peak_alloc_b = peak_res_b = 0.0
    used_samples: list[float] = []
    by_owner_live: dict[str, dict[str, Any]] = {}

    for r in rows:
        ev = str(r.get("event") or r.get("eventtype") or "").upper()
        name = str(r.get("name") or "unknown").strip()
        ptr = str(r.get("ptr") or "").strip()
        attr = _parse_attr_json(r.get("attr"))
        addr = str(attr.get("addr") or ptr or "").strip()
        owner = str(attr.get("owner") or r.get("owner") or name or "unknown").strip()
        size_b = _float_or_none(attr.get("size") if "size" in attr else r.get("size")) or 0.0
        used_b = _float_or_none(attr.get("used") if "used" in attr else r.get("used"))
        tot_b = _float_or_none(attr.get("total") if "total" in attr else r.get("total"))
        if used_b is not None:
            peak_alloc_b = max(peak_alloc_b, used_b)
            used_samples.append(used_b)
        if tot_b is not None:
            peak_res_b = max(peak_res_b, tot_b)

        if "MALLOC" in ev:
            malloc_count += 1
            if addr and size_b > 0:
                live[addr] = {"owner": owner, "name": name, "size_b": size_b}
        elif "FREE" in ev:
            free_count += 1
            if addr and addr in live:
                live.pop(addr)
        elif "OOM" in ev or "OOM_DETAIL" in attr:
            oom_events.append({
                "name": name,
                "owner": owner,
                "requested_mb": round(size_b / (1024.0 * 1024.0), 3) if size_b > 0 else None,
            })

    unpaired_b = 0.0
    for rec in live.values():
        unpaired_b += rec["size_b"]
        ob = by_owner_live.setdefault(rec["owner"], {"owner": rec["owner"], "count": 0, "unreleased_b": 0.0})
        ob["count"] += 1
        ob["unreleased_b"] += rec["size_b"]
    top_unreleased = [
        {"owner": v["owner"], "count": v["count"], "unreleased_mb": round(v["unreleased_b"] / (1024.0 * 1024.0), 3)}
        for v in sorted(by_owner_live.values(), key=lambda x: -x["unreleased_b"])[:10]
    ]

    trend = "insufficient_samples"
    if len(used_samples) >= 4:
        mid = len(used_samples) // 2
        first_avg = sum(used_samples[:mid]) / mid
        second_avg = sum(used_samples[mid:]) / (len(used_samples) - mid)
        if used_samples[-1] > used_samples[0] * 1.15 and second_avg > first_avg * 1.10:
            trend = "rising_step"
        else:
            trend = "sawtooth_or_plateau"

    return {
        "source_id": source["source_id"],
        "relative_locator": locator,
        "rank_key": source["rank_key"],
        "capture_id": source["capture_id"],
        "rows_read": len(rows),
        "malloc_count": malloc_count,
        "free_count": free_count,
        "unpaired_malloc_count": len(live),
        "unpaired_malloc_mb": round(unpaired_b / (1024.0 * 1024.0), 3),
        "peak_allocated_mb": round(peak_alloc_b / (1024.0 * 1024.0), 3) if peak_alloc_b > 0 else None,
        "peak_reserved_mb": round(peak_res_b / (1024.0 * 1024.0), 3) if peak_res_b > 0 else None,
        "curve_trend": trend,
        "oom_event_count": len(oom_events),
        "oom_events": oom_events[:5],
        "top_unreleased_owners": top_unreleased,
    }


def _pick_col(fields: list[str], *candidates: str) -> str | None:
    norm_map = {_norm(f): f for f in fields}
    for cand in candidates:
        k = _norm(cand)
        if k in norm_map:
            return norm_map[k]
    return None


def parse_memory_csv(source: dict[str, Any], max_rows: int = 500_000) -> tuple[str, dict[str, Any]] | None:
    """Parse one memory CSV into a compact bounded summary dict."""
    path = _check_path(source["path"])
    stem = path.stem.lower()
    if stem.startswith("memory_record"):
        kind = "memory_record"
    elif stem.startswith("operator_memory"):
        kind = "operator_memory"
    elif stem.startswith("npu_module_mem"):
        kind = "npu_module_mem"
    elif stem.startswith(("memscope_dump", "memory_compare")):
        kind = "memscope_dump"
    else:
        return None

    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        fields = reader.fieldnames or []
        if not fields or len(fields) > 128:
            return None

        if kind == "memory_record":
            c_alloc = _pick_col(fields, "Total Allocated(MB)", "Total Allocated", "Allocated(MB)")
            c_res = _pick_col(fields, "Total Reserved(MB)", "Total Reserved", "Reserved(MB)")
            c_act = _pick_col(fields, "Total Active(MB)", "Total Active", "Active(MB)")
            c_ts = _pick_col(fields, "Timestamp(us)", "Timestamp(ns)", "Timestamp")
            c_comp = _pick_col(fields, "Component", "Device Type")
            if not c_alloc and not c_res:
                return None
            rows_read = 0
            peak_alloc = peak_res = peak_act = None
            peak_ts = None
            by_component: dict[str, dict[str, float]] = {}
            for raw in reader:
                rows_read += 1
                if rows_read > max_rows:
                    break
                alloc = _float_or_none(raw.get(c_alloc)) if c_alloc else None
                res = _float_or_none(raw.get(c_res)) if c_res else None
                act = _float_or_none(raw.get(c_act)) if c_act else None
                comp = str(raw.get(c_comp) or "PTA").strip() if c_comp else "PTA"
                if alloc is not None and (peak_alloc is None or alloc > peak_alloc):
                    peak_alloc = alloc
                    peak_ts = str(raw.get(c_ts)).strip() if c_ts and raw.get(c_ts) else peak_ts
                if res is not None and (peak_res is None or res > peak_res):
                    peak_res = res
                if act is not None and (peak_act is None or act > peak_act):
                    peak_act = act
                cb = by_component.setdefault(comp, {"peak_allocated_mb": 0.0, "peak_reserved_mb": 0.0})
                if alloc is not None and alloc > cb["peak_allocated_mb"]:
                    cb["peak_allocated_mb"] = round(alloc, 3)
                if res is not None and res > cb["peak_reserved_mb"]:
                    cb["peak_reserved_mb"] = round(res, 3)
            frag_pct = None
            if peak_res and peak_res > 0 and peak_alloc is not None:
                frag_pct = round(max(0.0, (peak_res - peak_alloc) * 100.0 / peak_res), 2)
            return ("memory_record", {
                "source_id": source["source_id"], "relative_locator": source["relative_locator"],
                "rank_key": source["rank_key"], "capture_id": source["capture_id"],
                "rows_read": rows_read,
                "peak_allocated_mb": None if peak_alloc is None else round(peak_alloc, 3),
                "peak_reserved_mb": None if peak_res is None else round(peak_res, 3),
                "peak_active_mb": None if peak_act is None else round(peak_act, 3),
                "peak_fragmentation_pct": frag_pct,
                "peak_timestamp_raw": peak_ts,
                "by_component": by_component,
            })

        if kind == "operator_memory":
            c_name = _pick_col(fields, "Name", "Op Name")
            c_size = _pick_col(fields, "Size(KB)", "Size(MB)", "Size")
            c_rel = _pick_col(fields, "Release Time(us)", "Release Time(ns)", "Release Time")
            c_alloc_tot = _pick_col(fields, "Allocation Total Allocated(MB)", "Total Allocated(MB)")
            if not c_name or not c_size:
                return None
            is_mb = "mb" in _norm(c_size)
            by_op: dict[str, dict[str, Any]] = {}
            unreleased_kb = 0.0
            unreleased_count = 0
            peak_tot_mb = None
            rows_read = 0
            for raw in reader:
                rows_read += 1
                if rows_read > max_rows:
                    break
                name = str(raw.get(c_name) or "unknown").strip()
                sz = _float_or_none(raw.get(c_size))
                if sz is None:
                    continue
                kb = sz * 1024.0 if is_mb else sz
                rel = str(raw.get(c_rel) or "").strip() if c_rel else ""
                unreleased = bool(c_rel) and (rel in ("", "N/A", "-1", "0"))
                if unreleased and kb > 0:
                    unreleased_kb += kb
                    unreleased_count += 1
                b = by_op.setdefault(name, {"name": name, "count": 0, "total_kb": 0.0, "max_kb": 0.0, "unreleased_kb": 0.0})
                b["count"] += 1
                b["total_kb"] += kb
                if kb > b["max_kb"]:
                    b["max_kb"] = kb
                if unreleased and kb > 0:
                    b["unreleased_kb"] += kb
                if c_alloc_tot:
                    tot = _float_or_none(raw.get(c_alloc_tot))
                    if tot is not None and (peak_tot_mb is None or tot > peak_tot_mb):
                        peak_tot_mb = tot
            top_ops = sorted(by_op.values(), key=lambda x: -x["total_kb"])[:15]
            for it in top_ops:
                it["total_mb"] = round(it.pop("total_kb") / 1024.0, 3)
                it["max_mb"] = round(it.pop("max_kb") / 1024.0, 3)
                it["unreleased_mb"] = round(it.pop("unreleased_kb") / 1024.0, 3)
            return ("operator_memory", {
                "source_id": source["source_id"], "relative_locator": source["relative_locator"],
                "rank_key": source["rank_key"], "capture_id": source["capture_id"],
                "rows_read": rows_read,
                "unreleased_count": unreleased_count,
                "unreleased_total_mb": round(unreleased_kb / 1024.0, 3),
                "peak_total_allocated_mb": None if peak_tot_mb is None else round(peak_tot_mb, 3),
                "top_allocators": top_ops,
            })

        if kind == "npu_module_mem":
            c_comp = _pick_col(fields, "Component", "Module")
            c_res = _pick_col(fields, "Total Reserved(MB)", "Total Reserved(KB)", "Total Reserved")
            if not c_res:
                return None
            is_kb = "kb" in _norm(c_res)
            by_mod: dict[str, float] = {}
            rows_read = 0
            for raw in reader:
                rows_read += 1
                if rows_read > max_rows:
                    break
                mod = str(raw.get(c_comp) or "UNKNOWN").strip() if c_comp else "UNKNOWN"
                val = _float_or_none(raw.get(c_res))
                if val is None:
                    continue
                mb = val / 1024.0 if is_kb else val
                if mod not in by_mod or mb > by_mod[mod]:
                    by_mod[mod] = round(mb, 3)
            return ("npu_module_mem", {
                "source_id": source["source_id"], "relative_locator": source["relative_locator"],
                "rank_key": source["rank_key"], "capture_id": source["capture_id"],
                "rows_read": rows_read,
                "peak_reserved_by_module_mb": by_mod,
            })

        if kind == "memscope_dump":
            norm_fields = {_norm(f): f for f in fields}
            if not ({"event", "eventtype"} & norm_fields.keys()):
                return None
            rows = []
            for idx, raw in enumerate(reader, 1):
                if idx > max_rows or None in raw:
                    break
                rows.append({_norm(k): v for k, v in raw.items()})
            return ("msmemscope", _summarize_memscope_rows(rows, source, source["relative_locator"]))
    return None


def parse_sqlite_memory(source: dict[str, Any], max_rows: int = 500_000) -> list[tuple[str, dict[str, Any]]]:
    """Read optional MEMORY_RECORD / NPU_MODULE_MEM / MEMSCOPE_DUMP tables from a read-only SQLite DB."""
    path = _check_path(source["path"])
    _check_sqlite_readonly(path)
    out: list[tuple[str, dict[str, Any]]] = []
    con: sqlite3.Connection | None = None
    try:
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
        tables = {r[0].upper(): r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "MEMORY_RECORD" in tables:
            tname = tables["MEMORY_RECORD"]
            cols = {r[1].lower(): r[1] for r in con.execute(f"PRAGMA table_info({_quote(tname)})")}
            c_alloc = cols.get("totalallocated") or cols.get("total_allocated")
            c_res = cols.get("totalreserved") or cols.get("total_reserved")
            c_act = cols.get("totalactive") or cols.get("total_active")
            if c_alloc or c_res:
                sel = [_quote(c_alloc) if c_alloc else "NULL", _quote(c_res) if c_res else "NULL", _quote(c_act) if c_act else "NULL"]
                peak_a = peak_r = peak_act = None
                cnt = 0
                for a, r, act in con.execute(f"SELECT {', '.join(sel)} FROM {_quote(tname)} LIMIT ?", (max_rows,)):
                    cnt += 1
                    # Ascend DB stores bytes; normalize to MB if values look like bytes (> 1e6).
                    if isinstance(a, (int, float)) and (peak_a is None or a > peak_a):
                        peak_a = float(a)
                    if isinstance(r, (int, float)) and (peak_r is None or r > peak_r):
                        peak_r = float(r)
                    if isinstance(act, (int, float)) and (peak_act is None or act > peak_act):
                        peak_act = float(act)
                scale = (1024.0 * 1024.0) if (peak_r or peak_a or 0) > 100_000 else 1.0
                pa = None if peak_a is None else round(peak_a / scale, 3)
                pr = None if peak_r is None else round(peak_r / scale, 3)
                pact = None if peak_act is None else round(peak_act / scale, 3)
                frag = round(max(0.0, (pr - pa) * 100.0 / pr), 2) if (pr and pr > 0 and pa is not None) else None
                out.append(("memory_record", {
                    "source_id": source["source_id"], "relative_locator": f"{source['relative_locator']}#MEMORY_RECORD",
                    "rank_key": source["rank_key"], "capture_id": source["capture_id"],
                    "rows_read": cnt, "peak_allocated_mb": pa, "peak_reserved_mb": pr,
                    "peak_active_mb": pact, "peak_fragmentation_pct": frag, "by_component": {},
                }))
        for mtable in ("MEMSCOPE_DUMP", "LEAKS_DUMP"):
            if mtable in tables:
                tname = tables[mtable]
                cur = con.execute(f"SELECT * FROM {_quote(tname)} LIMIT ?", (max_rows,))
                cnames = [_norm(d[0]) for d in (cur.description or [])]
                mrows = [dict(zip(cnames, vals)) for vals in cur]
                if mrows:
                    out.append(("msmemscope", _summarize_memscope_rows(
                        mrows, source, f"{source['relative_locator']}#{tname}"
                    )))
    except sqlite3.Error:
        return []
    finally:
        if con is not None:
            con.close()
    return out


def inspect_safetensors_header(
    source: dict[str, Any],
    *,
    max_header_bytes: int = 16 * 1024 * 1024,
) -> dict[str, Any] | None:
    """Zero-tensor-I/O .safetensors weight size reader (reads 8-byte length + JSON header only)."""
    path = _check_path(source["path"])
    try:
        with path.open("rb") as handle:
            prefix = handle.read(8)
            if len(prefix) < 8:
                return None
            header_len = struct.unpack("<Q", prefix)[0]
            if header_len == 0 or header_len > max_header_bytes:
                return None
            raw = handle.read(header_len)
            if len(raw) != header_len:
                return None
        meta = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, ValueError, struct.error):
        return None
    if not isinstance(meta, dict):
        return None
    total_bytes = 0
    tensor_count = 0
    by_dtype: dict[str, int] = {}
    for name, info in meta.items():
        if name == "__metadata__" or not isinstance(info, dict):
            continue
        dtype = str(info.get("dtype") or "").upper()
        shape = info.get("shape")
        bpe = _SAFETENSORS_DTYPE_BYTES.get(dtype)
        if bpe is None or not isinstance(shape, list):
            continue
        numel = 1
        valid = True
        for dim in shape:
            if isinstance(dim, int) and dim >= 0:
                numel *= dim
            else:
                valid = False
                break
        if not valid:
            continue
        sz = numel * bpe
        total_bytes += sz
        tensor_count += 1
        by_dtype[dtype] = by_dtype.get(dtype, 0) + sz
    if tensor_count == 0:
        return None
    return {
        "source_id": source["source_id"],
        "relative_locator": source["relative_locator"],
        "priority": "P3",
        "tensor_count": tensor_count,
        "total_weight_mb": round(total_bytes / (1024.0 * 1024.0), 3),
        "by_dtype_mb": {k: round(v / (1024.0 * 1024.0), 3) for k, v in sorted(by_dtype.items())},
    }


def parse_model_config_memory(source: dict[str, Any], data: dict[str, Any]) -> dict[str, Any] | None:
    """Estimate theoretical P4 FP16 weight footprint from an HF config.json if present."""
    h = data.get("hidden_size")
    layers = data.get("num_hidden_layers")
    if not (isinstance(h, int) and h > 0 and isinstance(layers, int) and layers > 0):
        return None
    inter = data.get("intermediate_size") if isinstance(data.get("intermediate_size"), int) else (4 * h)
    vocab = data.get("vocab_size") if isinstance(data.get("vocab_size"), int) else 32000
    n_experts = data.get("num_local_experts") or data.get("n_routed_experts") or 1
    if not isinstance(n_experts, int) or n_experts < 1:
        n_experts = 1
    # Conservative dense/MoE transformer parameter count estimate (QKV+O ~4h^2, MLP ~3*h*inter*experts, embed ~vocab*h)
    attn_params = 4 * h * h
    mlp_params = 3 * h * inter * n_experts
    total_params = layers * (attn_params + mlp_params) + vocab * h
    est_mb = round(total_params * 2.0 / (1024.0 * 1024.0), 3)
    return {
        "source_id": source["source_id"],
        "relative_locator": source["relative_locator"],
        "priority": "P4",
        "estimated_params_b": round(total_params / 1e9, 3),
        "estimated_fp16_weight_mb": est_mb,
    }


def _infer_tp_divisor(ancillary: dict[str, Any]) -> int | None:
    """Infer unambiguous Tensor Parallelism divisor from group_mapping if present."""
    tp_sizes: set[int] = set()
    for gm in ancillary.get("group_mapping") or []:
        groups = (gm or {}).get("groups") or {}
        for gdetail in groups.values():
            if not isinstance(gdetail, dict):
                continue
            gname = str(gdetail.get("group_name") or "").lower().strip()
            ranks = gdetail.get("global_ranks") or []
            if not isinstance(ranks, list) or len(ranks) < 2:
                continue
            if gname == "tp" or gname.startswith(("tp_", "tp-", "tensor_model_parallel")):
                tp_sizes.add(len(set(map(str, ranks))))
    if len(tp_sizes) == 1:
        val = next(iter(tp_sizes))
        return val if val >= 2 else None
    return None


def reconcile_memory_p0_p4(ancillary: dict[str, Any]) -> dict[str, Any] | None:
    """Reconcile P0-P4 memory evidence without double-counting containers and children."""
    mem_recs = ancillary.get("memory_record") or []
    op_mems = ancillary.get("operator_memory") or []
    mod_mems = ancillary.get("npu_module_mem") or []
    ms_mems = ancillary.get("msmemscope") or []
    st_weights = ancillary.get("safetensors_weights") or []
    cfg_ests = ancillary.get("model_config_mem_est") or []

    if not (mem_recs or op_mems or mod_mems or ms_mems or st_weights or cfg_ests):
        return None

    # Infer TP/world divisor only when explicitly available and unambiguous in group_mapping
    tp_div = _infer_tp_divisor(ancillary)
    ranks_seen = sorted({
        *(str(m.get("rank_key")) for m in mem_recs if m.get("rank_key")),
        *(str(m.get("rank_key")) for m in ms_mems if m.get("rank_key")),
        *(str(m.get("rank_key")) for m in mod_mems if m.get("rank_key")),
        *(str(m.get("rank_key")) for m in op_mems if m.get("rank_key")),
    })
    if not ranks_seen:
        ranks_seen = ["global:unknown"]

    total_p3_weight_mb = round(sum(float(w.get("total_weight_mb") or 0.0) for w in st_weights), 3) if st_weights else None
    p4_weight_mb = float(cfg_ests[0]["estimated_fp16_weight_mb"]) if cfg_ests else None
    p3_per_rank_mb = round(total_p3_weight_mb / tp_div, 3) if (total_p3_weight_mb is not None and tp_div) else None
    p4_per_rank_mb = round(p4_weight_mb / tp_div, 3) if (p4_weight_mb is not None and tp_div) else None

    by_rank: dict[str, Any] = {}
    for rk in ranks_seen:
        rec = next((m for m in mem_recs if m.get("rank_key") == rk), None)
        ms = next((m for m in ms_mems if m.get("rank_key") == rk), None)
        mod = next((m for m in mod_mems if m.get("rank_key") == rk), None)
        opm = next((m for m in op_mems if m.get("rank_key") == rk), None)

        peak_res = (rec or {}).get("peak_reserved_mb")
        if peak_res is None:
            peak_res = (ms or {}).get("peak_reserved_mb")
        peak_alloc = (rec or {}).get("peak_allocated_mb")
        if peak_alloc is None:
            peak_alloc = (ms or {}).get("peak_allocated_mb")

        frag_mb = None
        frag_pct = None
        if peak_res is not None and peak_alloc is not None:
            frag_mb = round(max(0.0, float(peak_res) - float(peak_alloc)), 3)
            if float(peak_res) > 0:
                frag_pct = round(frag_mb * 100.0 / float(peak_res), 2)

        mods = (mod or {}).get("peak_reserved_by_module_mb") or {}
        # PTA is the container tracked by memory_record; only add non-PTA modules (HCCL/GE/APP) to avoid double-counting.
        non_pta_mb = round(sum(float(v) for k, v in mods.items() if str(k).upper() != "PTA"), 3) if mods else 0.0
        pta_mod_mb = mods.get("PTA")

        unreleased_mb = None
        unreleased_src = None
        if ms and ms.get("unpaired_malloc_mb") is not None:
            unreleased_mb = float(ms["unpaired_malloc_mb"])
            unreleased_src = "msmemscope_unpaired_malloc"
        elif opm and opm.get("unreleased_total_mb") is not None:
            unreleased_mb = float(opm["unreleased_total_mb"])
            unreleased_src = "operator_memory_unreleased"

        # Non-overlapping accounting ledger against observed peak_reserved_mb (P0/P1)
        known_sum_mb = None
        residual_mb = None
        if peak_alloc is not None:
            known_sum_mb = round(float(peak_alloc) + float(frag_mb or 0.0) + non_pta_mb, 3)
            if peak_res is not None:
                # Compare against PTA + non-PTA whole-device envelope
                whole_device_mb = round(float(peak_res) + non_pta_mb, 3)
                residual_mb = round(whole_device_mb - known_sum_mb, 3)

        by_rank[rk] = {
            "rank_key": rk,
            "p0_p1_peak_reserved_mb": peak_res,
            "p0_p1_peak_allocated_mb": peak_alloc,
            "allocator_fragmentation_mb": frag_mb,
            "allocator_fragmentation_pct": frag_pct,
            "p0_pta_module_reserved_mb": pta_mod_mb,
            "p0_non_pta_modules_mb": non_pta_mb if mods else None,
            "unreleased_persistent_mb": unreleased_mb,
            "unreleased_source": unreleased_src,
            "oom_event_count": int((ms or {}).get("oom_event_count") or 0),
            "curve_trend": (ms or {}).get("curve_trend"),
            "p3_per_rank_weight_mb": p3_per_rank_mb,
            "p4_per_rank_fp16_mb": p4_per_rank_mb,
            "known_non_overlapping_sum_mb": known_sum_mb,
            "residual_mb": residual_mb,
        }

    return {
        "schema_version": "va-profile-memory-reconcile/1.0",
        "inferred_tp_size": tp_div,
        "p3_safetensors_total_mb": total_p3_weight_mb,
        "p3_per_rank_weight_mb": p3_per_rank_mb,
        "p3_shard_count": len(st_weights),
        "p4_config_estimated_fp16_mb": p4_weight_mb,
        "p4_per_rank_fp16_mb": p4_per_rank_mb,
        "weights_scope": f"tp_sharded_div_{tp_div}" if tp_div else "global_unsharded_reference",
        "by_rank": by_rank,
        "note": "P0/P1 PTA allocated+fragmentation are summed with non-PTA modules (HCCL/GE/APP) only; P3/P4 global weights are divided by TP size only when explicitly mapped in group_mapping.",
    }
