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
    if path.suffix.lower() == ".json" and stem == "communication_group":
        if source["size_bytes"] > 16 * 1024 * 1024:
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        groups = {}
        for ghash, detail in data.items():
            if isinstance(detail, dict):
                groups[str(ghash)] = {
                    "group_name": str(detail.get("group_name") or detail.get("pg_name") or detail.get("name") or "unknown"),
                    "group_rank": detail.get("group_rank"),
                    "global_ranks": detail.get("global_ranks") or detail.get("ranks") or detail.get("rank_set") or [],
                }
        if groups:
            return ("group_mapping", {
                "source_id": source["source_id"], "relative_locator": source["relative_locator"],
                "rank_key": source["rank_key"], "capture_id": source["capture_id"], "groups": groups,
            })
        return None
    if path.suffix.lower() == ".json" and stem in ("cluster_communication", "cluster_communication_matrix"):
        if source["size_bytes"] > 64 * 1024 * 1024:
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        if stem == "cluster_communication":
            groups = []
            for gkey, steps in data.items():
                if not isinstance(steps, dict):
                    continue
                groups.append({"group": str(gkey), "steps": list(steps.keys())[:10]})
            return ("cluster_communication", {
                "source_id": source["source_id"], "relative_locator": source["relative_locator"],
                "group_count": len(groups), "groups": groups[:32],
            })
        transports: dict[str, dict[str, Any]] = {}
        for step_map in data.values():
            if not isinstance(step_map, dict):
                continue
            for link_map in step_map.values():
                if not isinstance(link_map, dict):
                    continue
                for detail in link_map.values():
                    if not isinstance(detail, dict):
                        continue
                    tt = str(detail.get("Transport Type") or detail.get("transport_type") or "UNKNOWN").upper()
                    sz = _float_or_none(detail.get("Transit Size(MB)")) or 0.0
                    tm = _float_or_none(detail.get("Transit Time(ms)")) or 0.0
                    bw = _float_or_none(detail.get("Bandwidth(GB/s)"))
                    b = transports.setdefault(tt, {"transport": tt, "links": 0, "total_size_mb": 0.0,
                                                   "total_time_ms": 0.0, "min_bw_gbs": None, "max_bw_gbs": None})
                    b["links"] += 1; b["total_size_mb"] += sz; b["total_time_ms"] += tm
                    if bw is not None and sz > 0:
                        b["min_bw_gbs"] = bw if b["min_bw_gbs"] is None else min(b["min_bw_gbs"], bw)
                        b["max_bw_gbs"] = bw if b["max_bw_gbs"] is None else max(b["max_bw_gbs"], bw)
        if transports:
            rows_out = []
            for b in sorted(transports.values(), key=lambda x: -x["total_size_mb"]):
                row = {k: (round(v, 4) if isinstance(v, float) else v) for k, v in b.items()}
                if b["total_time_ms"] > 0:
                    row["weighted_bw_gbs"] = round(b["total_size_mb"] / b["total_time_ms"], 4)
                rows_out.append(row)
            return ("communication_matrix", {
                "source_id": source["source_id"], "relative_locator": source["relative_locator"],
                "rank_key": source["rank_key"], "capture_id": source["capture_id"], "transports": rows_out,
            })
    return None


_CLUSTER_DB_TABLES = {
    "CLUSTERSTEPTRACETIME",
    "COMMUNICATIONGROUPMAPPING",
    "CLUSTERCOMMUNICATIONBANDWIDTH",
    "CLUSTERCOMMUNICATIONMATRIX",
    "CLUSTERCOMMUNICATIONTIME",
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


def _is_total_summary_row(name: Any) -> bool:
    low = str(name or "").strip().lower()
    return low.startswith("total op info") or low == "total"


def parse_cluster_analysis_db(source: dict[str, Any], max_rows: int = 200_000) -> list[tuple[str, dict[str, Any]]] | None:
    """Parse msprof-analyze cluster_analysis.db / cluster.db read-only.

    Returns None when the database is NOT a cluster analysis database (e.g. a
    normal rank timeline DB or invalid schema), so caller can validate normally.
    """
    path = _check_path(source["path"])
    con: sqlite3.Connection | None = None
    try:
        con = _open_ro_sqlite(path)
        tables = {r[0].upper(): r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "TASK" in tables or "EVENTS" in tables or not (_CLUSTER_DB_TABLES & tables.keys()):
            return None

        def table_rows(key: str) -> list[dict[str, Any]]:
            tname = tables[key]
            cur = con.execute(f"SELECT * FROM {_quote(tname)} LIMIT ?", (max_rows,))
            names = [_norm(d[0]) for d in (cur.description or [])]
            return [dict(zip(names, vals)) for vals in cur]

        out: list[tuple[str, dict[str, Any]]] = []

        if "COMMUNICATIONGROUPMAPPING" in tables:
            groups: dict[str, dict[str, Any]] = {}
            for r in table_rows("COMMUNICATIONGROUPMAPPING"):
                gname = str(r.get("groupname") or r.get("groupid") or "unknown")
                pg = str(r.get("pgname") or r.get("type") or r.get("groupid") or "unknown")
                rset = r.get("rankset") or r.get("globalranks") or ""
                if isinstance(rset, str):
                    ranks = [x.strip() for x in re.split(r"[,;\s]+", rset.strip("[]() ")) if x.strip()]
                elif isinstance(rset, list):
                    ranks = rset
                else:
                    ranks = []
                groups[gname] = {"group_name": pg, "group_type": str(r.get("type") or "unknown"), "global_ranks": ranks}
            if groups:
                out.append(("group_mapping", {
                    "source_id": source["source_id"], "relative_locator": f"{source['relative_locator']}#CommunicationGroupMapping",
                    "rank_key": source["rank_key"], "capture_id": source["capture_id"], "groups": groups,
                }))

        if "CLUSTERSTEPTRACETIME" in tables:
            rows = table_rows("CLUSTERSTEPTRACETIME")
            comp_vals, comm_vals, free_vals, sample_rows = [], [], [], []
            for r in rows:
                rid = str(r.get("index") or r.get("rank") or r.get("rankid") or r.get("deviceid") or "unknown")
                comp = _float_or_none(r.get("computing"))
                comm_no = _float_or_none(r.get("communicationnotoverlapped") if "communicationnotoverlapped" in r else r.get("communication"))
                free = _float_or_none(r.get("free"))
                if comp is not None: comp_vals.append((rid, comp))
                if comm_no is not None: comm_vals.append((rid, comm_no))
                if free is not None: free_vals.append((rid, free))
                if len(sample_rows) < 64:
                    sample_rows.append({"rank": rid, "step": r.get("step"), "computing": comp, "comm_not_overlapped": comm_no, "free": free})
            if rows:
                out.append(("cluster_step_trace", {
                    "source_id": source["source_id"], "relative_locator": f"{source['relative_locator']}#ClusterStepTraceTime",
                    "row_count": len(rows),
                    "computing_spread": {"min": min(comp_vals, key=lambda x: x[1]), "max": max(comp_vals, key=lambda x: x[1])} if comp_vals else None,
                    "comm_not_overlapped_spread": {"min": min(comm_vals, key=lambda x: x[1]), "max": max(comm_vals, key=lambda x: x[1])} if comm_vals else None,
                    "free_spread": {"min": min(free_vals, key=lambda x: x[1]), "max": max(free_vals, key=lambda x: x[1])} if free_vals else None,
                    "sample_rows": sample_rows[:32],
                }))

        if "CLUSTERCOMMUNICATIONBANDWIDTH" in tables:
            agg: dict[tuple[str, str], dict[str, Any]] = {}
            filtered_total = 0
            for r in table_rows("CLUSTERCOMMUNICATIONBANDWIDTH"):
                op_nm = r.get("hcclopname") or r.get("opname") or r.get("name")
                if _is_total_summary_row(op_nm):
                    filtered_total += 1
                    continue
                grp = str(r.get("groupname") or "unknown")
                tt = str(r.get("bandtype") or r.get("transporttype") or "UNKNOWN").upper()
                sz = _float_or_none(r.get("transitsize")) or 0.0
                tm = _float_or_none(r.get("transittime")) or 0.0
                bw = _float_or_none(r.get("bandwidth"))
                lpr = _float_or_none(r.get("largepacketratio"))
                pkg = _float_or_none(r.get("packagesize"))
                b = agg.setdefault((grp, tt), {
                    "group": grp, "transport": tt, "row_count": 0,
                    "total_size_mb": 0.0, "total_time_ms": 0.0,
                    "bw_samples": [], "small_packet_rows": 0, "low_bw_rows": 0,
                })
                b["row_count"] += 1
                b["total_size_mb"] += sz
                b["total_time_ms"] += tm
                if bw is not None and sz > 0:
                    b["bw_samples"].append(bw)
                    if (tt == "SDMA" and bw < 2.0) or (tt == "RDMA" and bw < 1.0):
                        b["low_bw_rows"] += 1
                if (lpr is not None and lpr == 0.0) or (pkg is not None and 0.0 < pkg < 1.0):
                    b["small_packet_rows"] += 1
            by_group_transport = []
            for b in sorted(agg.values(), key=lambda x: -x["total_size_mb"]):
                samples = b.pop("bw_samples")
                eff_bw = round(b["total_size_mb"] / b["total_time_ms"], 4) if b["total_time_ms"] > 0 else None
                mean_bw = round(sum(samples) / len(samples), 4) if samples else None
                by_group_transport.append({
                    **{k: (round(v, 4) if isinstance(v, float) else v) for k, v in b.items()},
                    "effective_bw_gbs": eff_bw,
                    "mean_bw_gbs": mean_bw,
                    "min_bw_gbs": round(min(samples), 4) if samples else None,
                    "max_bw_gbs": round(max(samples), 4) if samples else None,
                })
            if by_group_transport:
                out.append(("cluster_comm_bandwidth", {
                    "source_id": source["source_id"], "relative_locator": f"{source['relative_locator']}#ClusterCommunicationBandwidth",
                    "rank_key": source["rank_key"], "capture_id": source["capture_id"],
                    "filtered_total_rows": filtered_total,
                    "by_group_transport": by_group_transport[:32],
                }))

        if "CLUSTERCOMMUNICATIONMATRIX" in tables:
            transports: dict[str, dict[str, Any]] = {}
            slow_links = []
            for r in table_rows("CLUSTERCOMMUNICATIONMATRIX"):
                if _is_total_summary_row(r.get("opname") or r.get("hcclopname")):
                    continue
                tt = str(r.get("transporttype") or "UNKNOWN").upper()
                sz = _float_or_none(r.get("transitsize")) or 0.0
                tm = _float_or_none(r.get("transittime")) or 0.0
                bw = _float_or_none(r.get("bandwidth"))
                b = transports.setdefault(tt, {"transport": tt, "links": 0, "total_size_mb": 0.0,
                                               "total_time_ms": 0.0, "min_bw_gbs": None, "max_bw_gbs": None})
                b["links"] += 1; b["total_size_mb"] += sz; b["total_time_ms"] += tm
                if bw is not None and sz > 0:
                    b["min_bw_gbs"] = bw if b["min_bw_gbs"] is None else min(b["min_bw_gbs"], bw)
                    b["max_bw_gbs"] = bw if b["max_bw_gbs"] is None else max(b["max_bw_gbs"], bw)
                    slow_links.append({
                        "src_rank": str(r.get("srcrank") if r.get("srcrank") is not None else "unknown"),
                        "dst_rank": str(r.get("dstrank") if r.get("dstrank") is not None else "unknown"),
                        "group": str(r.get("groupname") or "unknown"),
                        "transport": tt, "size_mb": round(sz, 4), "time_ms": round(tm, 4), "bw_gbs": round(bw, 4),
                    })
            if transports:
                rows_out = []
                for b in sorted(transports.values(), key=lambda x: -x["total_size_mb"]):
                    row = {k: (round(v, 4) if isinstance(v, float) else v) for k, v in b.items()}
                    if b["total_time_ms"] > 0:
                        row["weighted_bw_gbs"] = round(b["total_size_mb"] / b["total_time_ms"], 4)
                    rows_out.append(row)
                slow_links.sort(key=lambda x: x["bw_gbs"])
                out.append(("communication_matrix", {
                    "source_id": source["source_id"], "relative_locator": f"{source['relative_locator']}#ClusterCommunicationMatrix",
                    "rank_key": source["rank_key"], "capture_id": source["capture_id"],
                    "transports": rows_out, "slowest_links": slow_links[:10],
                }))

        return out or None
    except sqlite3.Error:
        return None
    finally:
        if con is not None:
            con.close()


def attribute_cross_rank_stragglers(
    summary_rows: list[dict[str, Any]] | None,
    *,
    sqlite_hccl: list[dict[str, Any]] | None = None,
    cluster_comm_bandwidth: list[dict[str, Any]] | None = None,
    communication_matrix: list[dict[str, Any]] | None = None,
    clock_alignment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Orthogonally separate slow-rank (host/dispatch or compute straggler) from slow-link."""
    rows = [r for r in (summary_rows or []) if r.get("available")]
    if len(rows) < 2:
        return {
            "classification": "insufficient_evidence",
            "reason": "fewer_than_2_ranks",
            "rank_count": len(rows),
            "straggler_ranks": [],
            "waiter_ranks": [],
            "slow_link_evidence": [],
            "supporting_sources": [],
        }

    uncovered_vals = sorted(int(r.get("uncovered_observed_ns") or 0) for r in rows)
    med_unc = uncovered_vals[(len(uncovered_vals) - 1) // 2]
    comp_vals = sorted(int(r.get("compute_union_ns") or 0) for r in rows if r.get("compute_union_ns") is not None)
    med_comp = comp_vals[(len(comp_vals) - 1) // 2] if comp_vals else 0

    host_stragglers: list[str] = []
    compute_stragglers: list[str] = []
    waiter_ranks: list[str] = []
    for r in rows:
        rk = str(r["rank_key"])
        sp = int(r.get("observed_span_ns") or 0)
        unc = int(r.get("uncovered_observed_ns") or 0)
        exp = int(r.get("exposed_comm_ns") or 0)
        comp = int(r.get("compute_union_ns") or 0)
        if sp > 0 and unc / sp >= 0.40 and unc > max(med_unc * 3, 50_000_000):
            host_stragglers.append(rk)
        elif sp > 0 and exp / sp >= 0.40:
            waiter_ranks.append(rk)
        if med_comp > 0 and (comp - med_comp) >= max(med_comp * 0.25, 10_000_000):
            compute_stragglers.append(rk)

    hccl_wait_ranks = []
    hccl_slow_transfer = []
    for sh in (sqlite_hccl or []):
        rk = str(sh.get("rank_key", "unknown"))
        for inst in (sh.get("top_instances") or []):
            gate = inst.get("wait_gate")
            if gate == "wait-caused" and rk not in hccl_wait_ranks:
                hccl_wait_ranks.append(rk)
            elif gate == "real-transfer-slow-suspected":
                bw = inst.get("transport_bw_gbs")
                tts = inst.get("transport_types") or []
                is_low = (bw is not None and (("SDMA" in tts and bw < 2.0) or ("RDMA" in tts and bw < 1.0) or ("HCCS" in tts and bw < 8.0)))
                if is_low:
                    hccl_slow_transfer.append({"rank_key": rk, "op_name": inst.get("op_name"), "bw_gbs": bw, "transports": tts})

    cluster_slow_links: list[dict[str, Any]] = []
    for cb in (cluster_comm_bandwidth or []):
        for row in (cb.get("by_group_transport") or []):
            if row.get("low_bw_rows", 0) > 0:
                cluster_slow_links.append({
                    "source": "cluster_comm_bandwidth",
                    "group": row.get("group"), "transport": row.get("transport"),
                    "effective_bw_gbs": row.get("effective_bw_gbs"), "low_bw_rows": row.get("low_bw_rows"),
                })
    for cm in (communication_matrix or []):
        for lk in (cm.get("slowest_links") or []):
            tt = str(lk.get("transport") or "").upper()
            bw = lk.get("bw_gbs")
            if bw is not None and ((tt == "RDMA" and bw < 1.0) or (tt == "SDMA" and bw < 2.0) or (tt == "HCCS" and bw < 8.0)):
                cluster_slow_links.append({"source": "communication_matrix", **lk})

    skew_ranks: list[str] = []
    for nd in ((clock_alignment or {}).get("nodes") or []):
        if nd.get("same_node_aligned") and (nd.get("max_start_skew_ms") or 0.0) >= 5.0 and nd.get("latest_rank"):
            skew_ranks.append(str(nd["latest_rank"]))

    ep_balance: dict[str, Any] = {}
    if len(comp_vals) >= 2 and med_comp > 0:
        c_mean = sum(comp_vals) / len(comp_vals)
        c_std = (sum((x - c_mean) ** 2 for x in comp_vals) / len(comp_vals)) ** 0.5
        ep_balance["compute_cv_pct"] = round(c_std * 100.0 / c_mean, 2) if c_mean > 0 else 0.0
        ep_balance["compute_max_min_ratio"] = round(max(comp_vals) / max(min(comp_vals), 1), 3)

    has_host_straggler = bool(host_stragglers and (waiter_ranks or hccl_wait_ranks))
    has_compute_straggler = bool(compute_stragglers and (waiter_ranks or hccl_wait_ranks) and not host_stragglers)
    has_slow_link = bool(hccl_slow_transfer or cluster_slow_links)

    supporting_sources = ["summary_rows"]
    if sqlite_hccl:
        supporting_sources.append("sqlite_hccl")
    if cluster_comm_bandwidth or communication_matrix:
        supporting_sources.append("cluster_link_evidence")
    if skew_ranks:
        supporting_sources.append("same_node_clock_skew")

    if (has_host_straggler or has_compute_straggler) and has_slow_link:
        cls = "mixed_straggler_and_link"
    elif has_host_straggler:
        cls = "slow_rank_host_or_dispatch"
    elif has_compute_straggler:
        cls = "slow_rank_compute"
    elif has_slow_link:
        cls = "slow_link_suspected"
    else:
        cls = "balanced"

    return {
        "classification": cls,
        "rank_count": len(rows),
        "straggler_ranks": sorted(set(host_stragglers or compute_stragglers)),
        "host_straggler_ranks": host_stragglers,
        "compute_straggler_ranks": compute_stragglers,
        "waiter_ranks": sorted(set(waiter_ranks) | set(hccl_wait_ranks)),
        "clock_skew_latest_ranks": skew_ranks,
        "slow_link_evidence": (hccl_slow_transfer + cluster_slow_links)[:10],
        "ep_load_balance": ep_balance,
        "supporting_sources": supporting_sources,
    }
