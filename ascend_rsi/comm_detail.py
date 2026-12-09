"""Offline SQLite HCCL per-instance analysis, parallel group mapping, and cluster_analysis_output support.

Invariants:
- Never guess TP/DP/EP/PP group labels when explicit group mapping is absent; keep group hash.
- Wait-First gate: per collective instance, classify wait-caused vs real-transfer-slow-suspected
  vs insufficient-evidence strictly from recorded Notify Wait / transport task evidence.
- All SQLite access is strictly read-only with WAL/sidecar rejection.
"""
from __future__ import annotations

import csv
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

from .engine import _check_path, _check_sqlite_readonly, _float_or_none, _norm, _quote


def parse_group_mapping(source: dict[str, Any]) -> dict[str, Any] | None:
    """Extract parallel_group_info mapping (group_hash -> group_name/global_ranks) from profiler_metadata.json."""
    path = _check_path(source["path"])
    if source["size_bytes"] > 16 * 1024 * 1024:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    raw_pg = data.get("parallel_group_info") or data.get("PARALLEL_GROUP_INFO")
    if isinstance(raw_pg, str):
        try:
            raw_pg = json.loads(raw_pg)
        except ValueError:
            raw_pg = None
    if not isinstance(raw_pg, dict) or not raw_pg:
        return None
    groups = {}
    for ghash, detail in raw_pg.items():
        if isinstance(detail, dict):
            groups[str(ghash)] = {
                "group_name": str(detail.get("group_name") or detail.get("name") or "unknown"),
                "group_rank": detail.get("group_rank"),
                "global_ranks": detail.get("global_ranks") or detail.get("ranks") or [],
            }
    if not groups:
        return None
    return {
        "source_id": source["source_id"],
        "relative_locator": source["relative_locator"],
        "rank_key": source["rank_key"],
        "capture_id": source["capture_id"],
        "groups": groups,
    }


def parse_sqlite_hccl(source: dict[str, Any], max_rows: int = 500_000) -> dict[str, Any] | None:
    """Parse COMMUNICATION_OP + COMMUNICATION_TASK_INFO (+ STRING_IDS) for Wait-First HCCL diagnosis."""
    path = _check_path(source["path"])
    _check_sqlite_readonly(path)
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
        con.execute("PRAGMA query_only = ON")
        tables = {r[0].upper(): r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "COMMUNICATION_OP" not in tables:
            return None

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
                    if isinstance(sid, int):
                        strings[sid] = "" if sval is None else str(sval)

        def decode(val: Any) -> str:
            if isinstance(val, int) and val in strings:
                return strings[val]
            return "unknown" if val is None else str(val)

        oc = cols(tables["COMMUNICATION_OP"])
        c_opid = pick(oc, "opId", "op_id", "id")
        c_name = pick(oc, "opName", "op_name", "name")
        c_type = pick(oc, "opType", "op_type")
        c_group = pick(oc, "groupName", "group_name")
        c_start = pick(oc, "startNs", "start_ns")
        c_end = pick(oc, "endNs", "end_ns")
        if not c_name or not c_start or not c_end:
            return None

        sel = [
            _quote(c_opid) if c_opid else "rowid",
            _quote(c_name), _quote(c_type) if c_type else "NULL",
            _quote(c_group) if c_group else "NULL",
            _quote(c_start), _quote(c_end),
        ]
        ops: dict[Any, dict[str, Any]] = {}
        for oid, nm, tp, grp, s_ns, e_ns in con.execute(f"SELECT {', '.join(sel)} FROM {_quote(tables['COMMUNICATION_OP'])} LIMIT ?", (max_rows,)):
            if not isinstance(s_ns, int) or not isinstance(e_ns, int) or e_ns < s_ns:
                continue
            ops[oid] = {
                "op_id": oid, "op_name": decode(nm), "op_type": decode(tp) if tp is not None else re.sub(r"__.*$", "", decode(nm)),
                "group_hash": decode(grp) if grp is not None else "unknown",
                "start_ns": s_ns, "end_ns": e_ns, "elapse_ns": e_ns - s_ns,
                "wait_ns": 0, "transport_ns": 0, "transport_bytes": 0, "transport_types": set(), "task_count": 0,
            }

        has_task_info = "COMMUNICATION_TASK_INFO" in tables
        if has_task_info:
            tc = cols(tables["COMMUNICATION_TASK_INFO"])
            t_opid = pick(tc, "opId", "op_id")
            t_type = pick(tc, "taskType", "task_type", "name")
            t_tr = pick(tc, "transportType", "transport_type")
            t_sz = pick(tc, "size", "dataSize", "data_size")
            t_start = pick(tc, "startNs", "start_ns")
            t_end = pick(tc, "endNs", "end_ns")
            t_dur = pick(tc, "durationNs", "duration_ns")
            if t_opid and (t_dur or (t_start and t_end)):
                tsel = [
                    _quote(t_opid),
                    _quote(t_type) if t_type else "NULL",
                    _quote(t_tr) if t_tr else "NULL",
                    _quote(t_sz) if t_sz else "0",
                    _quote(t_start) if t_start else "NULL",
                    _quote(t_end) if t_end else "NULL",
                    _quote(t_dur) if t_dur else "NULL",
                ]
                for oid, ttp, tr, sz, ts, te, td in con.execute(f"SELECT {', '.join(tsel)} FROM {_quote(tables['COMMUNICATION_TASK_INFO'])} LIMIT ?", (max_rows,)):
                    op = ops.get(oid)
                    if op is None:
                        continue
                    dur = td if isinstance(td, int) else ((te - ts) if (isinstance(ts, int) and isinstance(te, int) and te >= ts) else 0)
                    op["task_count"] += 1
                    tname = decode(ttp).lower()
                    trname = decode(tr).upper() if tr is not None else "UNKNOWN"
                    if "notify" in tname and "wait" in tname:
                        op["wait_ns"] += dur
                    elif any(k in tname for k in ("sdma", "rdma", "memcpy", "reduce", "hccs")) or trname in ("SDMA", "RDMA", "HCCS", "LOCAL", "PCIE"):
                        op["transport_ns"] += dur
                        if isinstance(sz, (int, float)) and sz > 0:
                            op["transport_bytes"] += int(sz)
                        if trname != "UNKNOWN":
                            op["transport_types"].add(trname)

        instances = []
        by_group_op: dict[tuple[str, str], dict[str, Any]] = {}
        for op in ops.values():
            elapse_ms = round(op["elapse_ns"] / 1e6, 4)
            wait_ms = round(op["wait_ns"] / 1e6, 4)
            tr_ms = round(op["transport_ns"] / 1e6, 4)
            mb = round(op["transport_bytes"] / (1024.0 * 1024.0), 4)
            bw = round((op["transport_bytes"] / 1e9) / (op["transport_ns"] / 1e9), 4) if op["transport_ns"] > 0 and op["transport_bytes"] > 0 else None
            if not has_task_info or op["task_count"] == 0:
                gate = "insufficient-evidence"
            elif op["elapse_ns"] > 0 and op["wait_ns"] / op["elapse_ns"] >= 0.40:
                gate = "wait-caused"
            elif op["transport_ns"] > 0 and op["transport_bytes"] > 0:
                gate = "real-transfer-slow-suspected"
            else:
                gate = "insufficient-evidence"
            inst = {
                "op_name": op["op_name"], "op_type": op["op_type"], "group_hash": op["group_hash"],
                "elapse_ms": elapse_ms, "notify_wait_ms": wait_ms, "transport_ms": tr_ms,
                "transport_mb": mb, "transport_bw_gbs": bw,
                "transport_types": sorted(op["transport_types"]), "wait_gate": gate,
            }
            instances.append(inst)
            gb = by_group_op.setdefault((op["group_hash"], op["op_type"]), {
                "group_hash": op["group_hash"], "op_type": op["op_type"], "count": 0,
                "elapse_ms": 0.0, "notify_wait_ms": 0.0, "transport_ms": 0.0, "transport_mb": 0.0,
            })
            gb["count"] += 1
            gb["elapse_ms"] += elapse_ms
            gb["notify_wait_ms"] += wait_ms
            gb["transport_ms"] += tr_ms
            gb["transport_mb"] += mb

        instances.sort(key=lambda x: -x["elapse_ms"])
        group_summary = [
            {k: (round(v, 4) if isinstance(v, float) else v) for k, v in g.items()}
            for g in sorted(by_group_op.values(), key=lambda x: -x["elapse_ms"])
        ]
        return {
            "source_id": source["source_id"], "relative_locator": f"{source['relative_locator']}#COMMUNICATION_OP",
            "rank_key": source["rank_key"], "capture_id": source["capture_id"],
            "has_task_info": has_task_info,
            "total_ops": len(instances),
            "by_group_op": group_summary[:20],
            "top_instances": instances[:15],
        }
    except sqlite3.Error:
        return None
    finally:
        if con is not None:
            con.close()


def parse_cluster_output(source: dict[str, Any], max_rows: int = 200_000) -> tuple[str, dict[str, Any]] | None:
    """Parse msprof-analyze cluster_analysis_output CSV/JSON files for large multi-node clusters."""
    path = _check_path(source["path"])
    stem = path.stem.lower()
    if path.suffix.lower() == ".csv" and stem.startswith("cluster_step_trace_time"):
        rows = []
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            fields = reader.fieldnames or []
            if not fields or len(fields) > 128:
                return None
            for idx, raw in enumerate(reader, 1):
                if idx > max_rows or None in raw:
                    break
                rows.append({k.strip(): (v.strip() if isinstance(v, str) else v) for k, v in raw.items()})
        if not rows:
            return None
        # Compute macro fast/slow rank spread across all ranks in cluster_step_trace_time.csv.
        comp_vals, comm_vals, free_vals = [], [], []
        rank_rows = []
        for r in rows:
            rid = r.get("Index") or r.get("Rank") or r.get("Device_id") or r.get("Rank ID") or "unknown"
            comp = _float_or_none(r.get("Computing"))
            comm_no = _float_or_none(r.get("Communication(Not Overlapped)"))
            free = _float_or_none(r.get("Free"))
            if comp is not None: comp_vals.append((rid, comp))
            if comm_no is not None: comm_vals.append((rid, comm_no))
            if free is not None: free_vals.append((rid, free))
            if len(rank_rows) < 64:
                rank_rows.append({"rank": rid, "step": r.get("Step"), "computing": comp, "comm_not_overlapped": comm_no, "free": free})
        return ("cluster_step_trace", {
            "source_id": source["source_id"], "relative_locator": source["relative_locator"],
            "row_count": len(rows),
            "computing_spread": {"min": min(comp_vals, key=lambda x: x[1]), "max": max(comp_vals, key=lambda x: x[1])} if comp_vals else None,
            "comm_not_overlapped_spread": {"min": min(comm_vals, key=lambda x: x[1]), "max": max(comm_vals, key=lambda x: x[1])} if comm_vals else None,
            "free_spread": {"min": min(free_vals, key=lambda x: x[1]), "max": max(free_vals, key=lambda x: x[1])} if free_vals else None,
            "sample_rows": rank_rows[:32],
        })
    if path.suffix.lower() == ".json" and stem == "cluster_communication":
        if source["size_bytes"] > 64 * 1024 * 1024:
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        groups = []
        for gkey, steps in data.items():
            if not isinstance(steps, dict):
                continue
            groups.append({"group": str(gkey), "steps": list(steps.keys())[:10]})
        return ("cluster_communication", {
            "source_id": source["source_id"], "relative_locator": source["relative_locator"],
            "group_count": len(groups), "groups": groups[:32],
        })
    return None
