"""Offline ACLGraph / Multi-Stream Event DAG & Critical Path analyzer.

Invariants:
- Same-stream FIFO edges follow strict `(start_ns, end_ns)` order per stream.
- Cross-stream sync edges are added ONLY when explicit eventId matches exist and
  satisfy monotonic ordering (`record.end_ns <= wait.start_ns`), preventing false
  cross-replay edges under ACLGraph replay.
- When explicit cross-stream eventId edges are absent in text exports, the module
  honestly reports `explicit_cross_stream_edges = 0` and computes dominant-stream
  critical path + concurrent stream overlap without fabricating sync edges.
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path
import sqlite3
import time
from typing import Any

from .correlate import _ns_from_us, iter_trace_events
from .engine import EngineError, _check_path, _check_sqlite_readonly, _quote
from .intervals import union_length

DAG_SCHEMA = "va-profile-dag/1.0"


def _ms(ns: int | float) -> float:
    return round(float(ns) / 1_000_000.0, 4)


def build_dag_critical_path(
    nodes: list[dict[str, Any]],
    cross_edges: list[tuple[int, int, str]],
    *,
    rank_key: str,
    window_id: str,
    start_ns: int,
    end_ns: int,
    backend: str,
    source_path: str,
    replay_info: dict[str, Any],
    limitations: list[str],
) -> dict[str, Any]:
    """Compute exact DAG longest-path (Critical Path) over same-stream FIFO + explicit sync edges."""
    if not nodes:
        return {
            "schema_version": DAG_SCHEMA, "backend": backend, "source_path": source_path,
            "rank_key": rank_key, "window": {"window_id": window_id, "start_ns": start_ns, "end_ns": end_ns},
            "node_count": 0, "stream_count": 0, "explicit_cross_stream_edges": 0,
            "critical_path": None, "aclgraph_replay": replay_info, "limitations": limitations,
        }

    # Build adjacency list: node index -> list of (next_idx, edge_kind, gap_ns)
    n = len(nodes)
    adj: list[list[tuple[int, str, int]]] = [[] for _ in range(n)]
    indeg = [0] * n
    by_stream: dict[str, list[int]] = {}
    for idx, nd in enumerate(nodes):
        by_stream.setdefault(str(nd["stream_id"]), []).append(idx)

    fifo_edges = 0
    for sid, idxs in by_stream.items():
        idxs.sort(key=lambda i: (nodes[i]["start_ns"], nodes[i]["end_ns"]))
        for a, b in zip(idxs, idxs[1:]):
            gap = max(0, nodes[b]["start_ns"] - nodes[a]["end_ns"])
            adj[a].append((b, "stream_fifo", gap))
            indeg[b] += 1
            fifo_edges += 1

    valid_cross = 0
    for u, v, etype in cross_edges:
        if 0 <= u < n and 0 <= v < n and u != v and nodes[u]["end_ns"] <= nodes[v]["start_ns"]:
            gap = max(0, nodes[v]["start_ns"] - nodes[u]["end_ns"])
            adj[u].append((v, etype, gap))
            indeg[v] += 1
            valid_cross += 1

    # Kahn topological order
    queue = [i for i in range(n) if indeg[i] == 0]
    topo = []
    head = 0
    while head < len(queue):
        u = queue[head]; head += 1
        topo.append(u)
        for v, _, _ in adj[u]:
            indeg[v] -= 1
            if indeg[v] == 0:
                queue.append(v)

    # Longest-path DP weighted by execution duration, plus wall-span DP (including edge gaps)
    # and FIFO-only baseline to quantify cross-stream sync impact.
    dp_exec = [nodes[i]["end_ns"] - nodes[i]["start_ns"] for i in range(n)]
    dp_wall = [nodes[i]["end_ns"] - nodes[i]["start_ns"] for i in range(n)]
    dp_fifo = [nodes[i]["end_ns"] - nodes[i]["start_ns"] for i in range(n)]
    parent: list[tuple[int, str, int] | None] = [None] * n
    for u in topo:
        for v, ekind, egap in adj[u]:
            vdur = nodes[v]["end_ns"] - nodes[v]["start_ns"]
            cand = dp_exec[u] + vdur
            if cand > dp_exec[v]:
                dp_exec[v] = cand
                parent[v] = (u, ekind, egap)
            cand_wall = dp_wall[u] + egap + vdur
            if cand_wall > dp_wall[v]:
                dp_wall[v] = cand_wall
            if ekind == "stream_fifo":
                cand_fifo = dp_fifo[u] + vdur
                if cand_fifo > dp_fifo[v]:
                    dp_fifo[v] = cand_fifo

    end_node = max(range(n), key=lambda i: dp_exec[i])
    path_idxs = []
    path_edges = []
    cur = end_node
    while cur is not None:
        path_idxs.append(cur)
        p = parent[cur]
        if p is None:
            break
        path_edges.append(p)
        cur = p[0]
    path_idxs.reverse()
    path_edges.reverse()

    # Summarize critical path breakdown
    comp_ns = comm_ns = other_ns = gap_ns = 0
    stream_time: dict[str, int] = {}
    op_contrib: dict[tuple[str, str], dict[str, Any]] = {}
    cross_on_cp = 0
    for idx in path_idxs:
        nd = nodes[idx]
        d = nd["end_ns"] - nd["start_ns"]
        k = nd.get("kind", "unknown")
        if k == "compute":
            comp_ns += d
        elif k == "communication":
            comm_ns += d
        else:
            other_ns += d
        sid = str(nd["stream_id"])
        stream_time[sid] = stream_time.get(sid, 0) + d
        ok = (k, str(nd.get("name", "unknown")))
        b = op_contrib.setdefault(ok, {"kind": ok[0], "name": ok[1], "count": 0, "duration_ns": 0})
        b["count"] += 1
        b["duration_ns"] += d
    for _, ekind, egap in path_edges:
        gap_ns += egap
        if ekind != "stream_fifo":
            cross_on_cp += 1

    # Per-stream utilization summary
    stream_stats = []
    for sid, idxs in sorted(by_stream.items()):
        busy = union_length([(nodes[i]["start_ns"], nodes[i]["end_ns"]) for i in idxs])
        kinds = Counter(nodes[i].get("kind", "unknown") for i in idxs)
        stream_stats.append({
            "stream_id": sid, "node_count": len(idxs), "busy_ms": _ms(busy),
            "dominant_kind": kinds.most_common(1)[0][0] if kinds else "unknown",
        })
    stream_stats.sort(key=lambda s: -s["busy_ms"])

    top_cp_ops = sorted(op_contrib.values(), key=lambda x: -x["duration_ns"])[:10]
    for op in top_cp_ops:
        op["duration_ms"] = _ms(op["duration_ns"])

    cp_exec_ns = dp_exec[end_node]
    cp_wall_ns = max(dp_wall)
    fifo_exec_ns = max(dp_fifo)
    span_ns = max(end_ns - start_ns, 1)
    return {
        "schema_version": DAG_SCHEMA,
        "backend": backend,
        "source_path": source_path,
        "rank_key": rank_key,
        "window": {"window_id": window_id, "start_ns": start_ns, "end_ns": end_ns, "duration_ms": _ms(end_ns - start_ns)},
        "node_count": n,
        "stream_count": len(by_stream),
        "fifo_edges": fifo_edges,
        "explicit_cross_stream_edges": valid_cross,
        "streams": stream_stats[:12],
        "critical_path": {
            "node_count": len(path_idxs),
            "cross_stream_hops": cross_on_cp,
            "exec_duration_ms": _ms(cp_exec_ns),
            "wall_duration_ms": _ms(cp_wall_ns),
            "without_cross_stream_exec_ms": _ms(fifo_exec_ns),
            "cross_stream_exec_delta_ms": _ms(max(0, cp_exec_ns - fifo_exec_ns)),
            "edge_gap_ms": _ms(gap_ns),
            "exec_share_of_window_pct": round(cp_exec_ns * 100.0 / span_ns, 2),
            "breakdown_ms": {
                "compute": _ms(comp_ns),
                "communication": _ms(comm_ns),
                "other": _ms(other_ns),
            },
            "dominant_streams": sorted(
                [{"stream_id": k, "duration_ms": _ms(v)} for k, v in stream_time.items()],
                key=lambda x: -x["duration_ms"],
            )[:6],
            "top_ops": top_cp_ops,
        },
        "aclgraph_replay": replay_info,
        "limitations": list(dict.fromkeys(limitations)),
    }


def analyze_dag_sqlite(
    db_path: Path,
    *,
    rank_key: str,
    window_id: str,
    start_ns: int,
    end_ns: int,
    max_rows: int = 500_000,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Build multi-stream DAG from read-only SQLite TASK (+ explicit eventId sync when present)."""
    path = _check_path(db_path)
    _check_sqlite_readonly(path)
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=0", uri=True, timeout=0)
        con.execute("PRAGMA query_only = ON")
        con.execute("PRAGMA trusted_schema = OFF")
        deadline = time.perf_counter() + max(1.0, float(timeout_s))
        con.set_progress_handler(lambda: 1 if time.perf_counter() > deadline else 0, 10_000)

        def authorizer(action, arg1, arg2, dbname, source):
            if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION):
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_PRAGMA and str(arg1).lower() in ("table_info", "query_only", "trusted_schema"):
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        con.set_authorizer(authorizer)
        tables = {r[0].upper(): r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "TASK" not in tables:
            raise EngineError("unsupported_schema", "SQLite DB has no TASK table for DAG analysis")

        tc = {r[1].lower(): r[1] for r in con.execute(f"PRAGMA table_info({_quote(tables['TASK'])})")}
        t_start = tc.get("startns") or tc.get("start_ns")
        t_end = tc.get("endns") or tc.get("end_ns")
        t_stream = tc.get("streamid") or tc.get("stream_id")
        t_gtid = tc.get("globaltaskid") or tc.get("global_task_id")
        t_type = tc.get("tasktype") or tc.get("task_type")
        t_event = tc.get("eventid") or tc.get("event_id")
        if not t_start or not t_end:
            raise EngineError("unsupported_schema", "TASK table requires startNs and endNs")

        strings: dict[int, str] = {}
        if "STRING_IDS" in tables:
            sc = {r[1].lower(): r[1] for r in con.execute(f"PRAGMA table_info({_quote(tables['STRING_IDS'])})")}
            if "id" in sc and "value" in sc:
                for sid, sval in con.execute(f"SELECT {_quote(sc['id'])}, {_quote(sc['value'])} FROM {_quote(tables['STRING_IDS'])} LIMIT ?", (max_rows,)):
                    if isinstance(sid, int):
                        strings[sid] = "" if sval is None else str(sval)

        def dec(v: Any) -> str:
            return strings[v] if isinstance(v, int) and v in strings else ("unknown" if v is None else str(v))

        # Decode unique globalTaskId names from COMPUTE_TASK_INFO when available.
        gtid_names: dict[int, str] = {}
        if "COMPUTE_TASK_INFO" in tables:
            cc = {r[1].lower(): r[1] for r in con.execute(f"PRAGMA table_info({_quote(tables['COMPUTE_TASK_INFO'])})")}
            cg, cn = cc.get("globaltaskid") or cc.get("global_task_id"), cc.get("name")
            if cg and cn:
                for g, nm in con.execute(f"SELECT {_quote(cg)}, {_quote(cn)} FROM {_quote(tables['COMPUTE_TASK_INFO'])} LIMIT ?", (max_rows,)):
                    if isinstance(g, int) and g not in gtid_names:
                        gtid_names[g] = dec(nm)

        sel = [
            _quote(t_start), _quote(t_end),
            _quote(t_stream) if t_stream else "'0'",
            _quote(t_gtid) if t_gtid else "NULL",
            _quote(t_type) if t_type else "NULL",
            _quote(t_event) if t_event else "NULL",
        ]
        nodes = []
        gtid_counts: Counter[int] = Counter()
        last_record_by_event: dict[str, int] = {}
        cross_edges: list[tuple[int, int, str]] = []
        for s_ns, e_ns, strm, gid, ttype, ev_id in con.execute(
            f"SELECT {', '.join(sel)} FROM {_quote(tables['TASK'])} WHERE {_quote(t_end)} > ? AND {_quote(t_start)} < ? ORDER BY {_quote(t_start)}, rowid LIMIT ?",
            (start_ns, end_ns, max_rows),
        ):
            if not isinstance(s_ns, int) or not isinstance(e_ns, int) or e_ns < s_ns:
                continue
            if isinstance(gid, int):
                gtid_counts[gid] += 1
            tt_str = dec(ttype)
            nm = gtid_names.get(gid, tt_str) if isinstance(gid, int) else tt_str
            low = (nm + " " + tt_str).lower()
            kind = "communication" if any(k in low for k in ("hccl", "hcom_", "allreduce", "alltoall", "allgather")) else (
                "sync" if ("event_record" in low or "event_wait" in low or "record_event" in low or "wait_event" in low) else "compute"
            )
            idx = len(nodes)
            nodes.append({"start_ns": s_ns, "end_ns": e_ns, "stream_id": str(strm), "name": nm, "kind": kind})
            if ev_id is not None and str(ev_id) not in ("", "-1", "0"):
                ekey = str(ev_id)
                if "record" in low:
                    last_record_by_event[ekey] = idx
                elif "wait" in low and ekey in last_record_by_event:
                    rec_idx = last_record_by_event[ekey]
                    if nodes[rec_idx]["stream_id"] != str(strm):
                        cross_edges.append((rec_idx, idx, "event_sync"))

        repeated = [g for g, c in gtid_counts.items() if c > 1]
        replay_info = {
            "replay_detected": bool(repeated),
            "repeated_global_task_ids": len(repeated),
            "max_task_repeat_count": max(gtid_counts.values(), default=0),
        }
        lims = []
        if not cross_edges:
            lims.append("No explicit cross-stream eventId Record->Wait pairs found in TASK; critical path reflects per-stream FIFO chains")
        if repeated:
            lims.append("ACLGraph replay detected; monotonic Record->Wait pairing prevents cross-replay false edges")
        return build_dag_critical_path(
            nodes, cross_edges, rank_key=rank_key, window_id=window_id, start_ns=start_ns, end_ns=end_ns,
            backend="sqlite", source_path=path.name, replay_info=replay_info, limitations=lims,
        )
    except sqlite3.Error as exc:
        raise EngineError("invalid_database", f"SQLite DAG analysis failed: {exc}") from None
    finally:
        if con is not None:
            con.close()


def analyze_dag_events(
    events: list[dict[str, Any]],
    *,
    trace_path: Path | None,
    rank_key: str,
    window_id: str,
    start_ns: int,
    end_ns: int,
    timeout_s: float = 60.0,
) -> dict[str, Any]:
    """Build multi-stream DAG from rank device events (+ optional trace_view.json explicit eventId edges)."""
    nodes = [
        {
            "start_ns": e["start_ns"], "end_ns": e["end_ns"],
            "stream_id": str(e.get("stream_id", "unknown")),
            "name": str(e.get("name", "unknown")),
            "kind": str(e.get("kind", "unknown")),
            "event_id": str(e.get("event_id", "")),
        }
        for e in events
        if e.get("activity", "device") == "device" and e.get("kind") != "logical_op"
        and e["end_ns"] > start_ns and e["start_ns"] < end_ns
    ]
    nodes.sort(key=lambda x: (x["start_ns"], x["end_ns"]))
    cross_edges: list[tuple[int, int, str]] = []
    record_event_count = wait_event_count = 0
    if trace_path is not None:
        # Check for explicit physical event_id on device/host record_event & wait_event records.
        last_rec: dict[str, tuple[int, str]] = {}
        stream_nodes: dict[str, list[int]] = {}
        for idx, nd in enumerate(nodes):
            stream_nodes.setdefault(nd["stream_id"], []).append(idx)
        for ev in iter_trace_events(trace_path, timeout_s=timeout_s):
            if ev.get("ph") != "X":
                continue
            nm = str(ev.get("name") or "").lower()
            if "record_event" not in nm and "wait_event" not in nm and "event_record" not in nm and "event_wait" not in nm:
                continue
            ts = _ns_from_us(ev.get("ts"))
            if ts is None or ts < start_ns - 50_000_000 or ts > end_ns + 50_000_000:
                continue
            args = ev.get("args") if isinstance(ev.get("args"), dict) else {}
            ev_id = args.get("event_id") or args.get("Event Id") or args.get("eventId")
            strm = args.get("Physic Stream Id") or args.get("stream_id") or args.get("Stream Id")
            if "record" in nm:
                record_event_count += 1
                if ev_id is not None and strm is not None:
                    # Anchor to last device node on that stream before ts
                    slist = stream_nodes.get(str(strm), [])
                    anchor = next((i for i in reversed(slist) if nodes[i]["start_ns"] <= ts), None)
                    if anchor is not None:
                        last_rec[str(ev_id)] = (anchor, str(strm))
            elif "wait" in nm:
                wait_event_count += 1
                if ev_id is not None and strm is not None and str(ev_id) in last_rec:
                    rec_idx, rec_s = last_rec[str(ev_id)]
                    if rec_s != str(strm):
                        slist = stream_nodes.get(str(strm), [])
                        target = next((i for i in slist if nodes[i]["start_ns"] >= nodes[rec_idx]["end_ns"]), None)
                        if target is not None:
                            cross_edges.append((rec_idx, target, "event_sync"))

    # Heuristic ACLGraph replay detection via repeated 3-op stream subgraph fingerprints.
    subgraphs: Counter[tuple[str, str, str, str]] = Counter()
    by_s: dict[str, list[dict[str, Any]]] = {}
    for nd in nodes:
        by_s.setdefault(nd["stream_id"], []).append(nd)
    for sid, seq in by_s.items():
        for a, b, c in zip(seq, seq[1:], seq[2:]):
            subgraphs[(sid, a["name"], b["name"], c["name"])] += 1
    max_sub = max(subgraphs.values(), default=0)
    top_motifs = [
        {"stream_id": k[0], "ops": [k[1], k[2], k[3]], "count": cnt}
        for k, cnt in subgraphs.most_common(5)
        if cnt >= 2
    ]
    replay_info = {
        "replay_detected": False,  # Text CSV lacks explicit ACLGraph capture/model replay IDs; report repeated layers neutrally
        "heuristic_replay_suspected": max_sub >= 3,
        "max_repeated_3op_motif": max_sub,
        "top_repeated_3op_motifs": top_motifs,
        "observed_record_event_ops": record_event_count,
        "observed_wait_event_ops": wait_event_count,
    }
    lims = []
    if not cross_edges:
        lims.append(
            f"Text/Chrome trace contained {record_event_count} record_event and {wait_event_count} wait_event calls without physical event_id/stream_id pairs; "
            "critical path reflects per-stream FIFO chains without fabricated cross-stream sync edges"
        )
    return build_dag_critical_path(
        nodes, cross_edges, rank_key=rank_key, window_id=window_id, start_ns=start_ns, end_ns=end_ns,
        backend="chrome_trace_and_events" if trace_path else "events_only",
        source_path=trace_path.name if trace_path else "kernel_details.csv",
        replay_info=replay_info, limitations=lims,
    )
