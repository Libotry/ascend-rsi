"""Bounded, stdlib-only offline memory profiling analysis for Ascend exports.

Supports:
- ASCEND_PROFILER_OUTPUT/memory_record.csv (timeline peak allocated/reserved/active & fragmentation)
- ASCEND_PROFILER_OUTPUT/operator_memory.csv (top allocating ops & unreleased/persistent allocations)
- ASCEND_PROFILER_OUTPUT/npu_module_mem.csv (module-level PTA/GE/HCCL/APP peak reserved)
- SQLite DB tables MEMORY_RECORD / NPU_OP_MEM / NPU_MODULE_MEM when present (read-only)
"""
from __future__ import annotations

import csv
from pathlib import Path
import sqlite3
from typing import Any

from .engine import _check_path, _check_sqlite_readonly, _float_or_none, _norm, _quote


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
    return None


def parse_sqlite_memory(source: dict[str, Any], max_rows: int = 500_000) -> list[tuple[str, dict[str, Any]]]:
    """Read optional MEMORY_RECORD / NPU_MODULE_MEM tables from a read-only SQLite DB."""
    path = _check_path(source["path"])
    _check_sqlite_readonly(path)
    out: list[tuple[str, dict[str, Any]]] = []
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
        con.execute("PRAGMA query_only = ON")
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
    except sqlite3.Error:
        return []
    finally:
        if con is not None:
            con.close()
    return out
