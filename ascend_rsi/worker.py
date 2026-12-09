"""Isolated, bounded CPU extraction worker. Never invokes a framework or device."""
from __future__ import annotations
import json
import os
from pathlib import Path
import sys


def main():
    spec_path, output_path = map(Path, sys.argv[1:3])
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    allowed = output_path.parent.resolve()
    sys.dont_write_bytecode = True

    def check_write(path):
        if isinstance(path, (str, bytes, os.PathLike)):
            p = Path(os.fsdecode(path)).resolve()
            if not p.is_relative_to(allowed):
                raise PermissionError("worker write outside its run directory")

    def audit(event, args):
        if event.startswith("socket.") or event in {"subprocess.Popen", "os.system", "os.exec", "os.posix_spawn"}:
            raise PermissionError("network/process execution forbidden in analysis worker")
        if event == "import" and args and str(args[0]).split(".")[0] in {"torch", "torch_npu", "tensorflow"}:
            raise PermissionError("framework/device imports forbidden")
        if event == "open":
            path, mode, flags = args
            if isinstance(path, (str, bytes, os.PathLike)):
                text = os.fsdecode(path)
                if text.startswith(("/dev/davinci", "/dev/npu", "\\\\.\\")):
                    raise PermissionError("device paths forbidden")
            if (mode and any(c in mode for c in "wax+")) or (isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC)):
                check_write(path)
        if event in {"os.remove", "os.rmdir", "os.mkdir", "os.chmod", "os.utime"}:
            check_write(args[0])
        if event in {"os.rename", "os.replace"}:
            check_write(args[0]); check_write(args[1])

    sys.addaudithook(audit)
    if spec.get("mode") == "correlate":
        from .correlate import correlate_sqlite, correlate_trace
        from .engine import EngineError, collect
        win = spec["window"]
        rank_key = spec["rank_key"]
        start_ns, end_ns = int(win["start_ns"]), int(win["end_ns"])
        min_gap_ms = float(spec.get("min_gap_ms", 1.0))
        top_gaps = int(spec.get("top_gaps", 10))
        max_calls = int(spec.get("max_calls", 50))
        timeout_s = float(spec.get("timeout_s", 120.0))
        if spec.get("db_path"):
            corr = correlate_sqlite(
                Path(spec["db_path"]), rank_key=rank_key, window_id=str(win["window_id"]),
                start_ns=start_ns, end_ns=end_ns, min_gap_ms=min_gap_ms,
                top_gaps=top_gaps, max_calls=max_calls, timeout_s=timeout_s,
            )
        elif spec.get("trace_path"):
            dev_intervals = []
            if spec.get("primary_path"):
                bundle = collect([spec["primary_path"]])
                for ev in bundle.get("events", []):
                    if ev.get("activity", "device") == "device" and ev.get("kind") != "logical_op":
                        if ev["end_ns"] > start_ns and ev["start_ns"] < end_ns:
                            dev_intervals.append((ev["start_ns"], ev["end_ns"]))
            corr = correlate_trace(
                Path(spec["trace_path"]), dev_intervals, rank_key=rank_key, window_id=str(win["window_id"]),
                start_ns=start_ns, end_ns=end_ns, min_gap_ms=min_gap_ms,
                top_gaps=top_gaps, max_calls=max_calls, timeout_s=timeout_s,
            )
        else:
            raise EngineError("NO_CORRELATION_SOURCE", "No SQLite DB or trace_view.json available for this rank")
        output_path.write_text(json.dumps(corr, ensure_ascii=False, default=str), encoding="utf-8")
        return

    if spec.get("mode") == "dag":
        from .dag import analyze_dag_events, analyze_dag_sqlite
        from .engine import EngineError, collect
        win = spec["window"]
        rank_key = spec["rank_key"]
        start_ns, end_ns = int(win["start_ns"]), int(win["end_ns"])
        timeout_s = float(spec.get("timeout_s", 120.0))
        if spec.get("db_path"):
            dag_res = analyze_dag_sqlite(
                Path(spec["db_path"]), rank_key=rank_key, window_id=str(win["window_id"]),
                start_ns=start_ns, end_ns=end_ns, timeout_s=timeout_s,
            )
        elif spec.get("primary_path"):
            bundle = collect([spec["primary_path"]])
            trace_p = Path(spec["trace_path"]) if spec.get("trace_path") else None
            dag_res = analyze_dag_events(
                bundle.get("events", []), trace_path=trace_p, rank_key=rank_key,
                window_id=str(win["window_id"]), start_ns=start_ns, end_ns=end_ns, timeout_s=timeout_s,
            )
        else:
            raise EngineError("NO_DAG_SOURCE", "No SQLite DB or primary device timeline available for DAG analysis")
        output_path.write_text(json.dumps(dag_res, ensure_ascii=False, default=str), encoding="utf-8")
        return

    from .engine import collect, summarize
    budgets = spec.get("budgets", {})
    limits = {k: v for k, v in budgets.items() if k in {"max_files", "max_depth", "max_rows", "max_bytes", "max_entries", "max_field_bytes", "max_sql_steps"}}
    limits["max_rows"] = min(limits.get("max_rows", 1000000), budgets.get("max_total_rows", 4000000))
    bundle = collect(spec["input_roots"], limits)
    selection = spec.get("window_selection", {})
    events = bundle.get("events", [])
    windows = None
    kind = selection.get("kind")
    if kind == "time_range":
        windows = [{"window_id": "user-window", "rank_key": rank,
                    "start_ns": int(selection["start_ns"]), "end_ns": int(selection["end_ns"])}
                   for rank in sorted({e["rank_key"] for e in events})]
    elif kind == "steps":
        windows = []
        selected = sorted({str(x) for x in selection.get("steps", [])})
        ranks = sorted({e["rank_key"] for e in events})
        if not ranks:
            raise ValueError("STEP_NOT_FOUND: no timed events available for requested steps")
        found_steps = set()
        missing_pairs = []
        for rank in ranks:
            for step in selected:
                rows = [e for e in events if e["rank_key"] == rank and str(e.get("step")) == step]
                if rows:
                    found_steps.add(step)
                    windows.append({"window_id": "step-" + step, "rank_key": rank,
                                    "start_ns": min(e["start_ns"] for e in rows),
                                    "end_ns": max(e["end_ns"] for e in rows)})
                else:
                    missing_pairs.append(f"{rank}@step-{step}")
        missing_steps = [s for s in selected if s not in found_steps]
        if missing_steps:
            raise ValueError(f"STEP_NOT_FOUND: requested steps have no complete event boundaries: {', '.join(missing_steps)}")
        if missing_pairs:
            bundle.setdefault("limitations", []).append(
                "Partial step coverage across ranks; missing: " + ", ".join(missing_pairs[:16])
                + (f" (+{len(missing_pairs) - 16} more)" if len(missing_pairs) > 16 else "")
            )
    summary = summarize(events, windows=windows, top_n=spec.get("top_n", 20), capabilities=bundle.get("capabilities")) if kind else None
    from .advisor_roofline import compute_roofline
    from .breakdown import build_hierarchical_breakdown, extract_sqlite_stage_markers
    from .clock_phase import analyze_same_node_clocks, infer_phase_hints
    from .comm_detail import attribute_cross_rank_stragglers
    from .memory import reconcile_memory_p0_p4
    from .patterns import scan_compute_diagnostics, scan_stream_patterns, segment_timeline
    anc = bundle.setdefault("ancillary", {})
    if anc.get("profiler_info"):
        clock_info = analyze_same_node_clocks(anc["profiler_info"], (summary or {}).get("rows"))
        anc["clock_alignment"] = clock_info
        if clock_info["clock_alignment_scope"] == "same_node_verified":
            bundle.setdefault("capabilities", {})["clock_alignment"] = "same_node_verified"
    if summary and summary.get("hotspots"):
        anc["phase_hint"] = infer_phase_hints(summary["hotspots"])
        if spec.get("chip"):
            anc["roofline"] = compute_roofline(summary["hotspots"], chip_name=spec.get("chip"))
    if events:
        anc["stream_patterns"] = scan_stream_patterns(events)
        anc["compute_diagnostics"] = scan_compute_diagnostics(events)
        anc["candidate_segments"] = segment_timeline(events)
    if summary and summary.get("rows"):
        anc["cross_rank_attribution"] = attribute_cross_rank_stragglers(
            summary["rows"],
            sqlite_hccl=anc.get("sqlite_hccl"),
            cluster_comm_bandwidth=anc.get("cluster_comm_bandwidth"),
            communication_matrix=anc.get("communication_matrix"),
            clock_alignment=anc.get("clock_alignment"),
        )
    mem_rec = reconcile_memory_p0_p4(anc)
    if mem_rec is not None:
        anc["memory_reconciliation"] = mem_rec
    sqlite_markers: dict[str, dict] = {}
    for src in bundle.get("sources") or []:
        if src.get("format") == "sqlite" and src.get("usage") == "primary":
            rk = str(src.get("rank_key", "unknown:unknown"))
            if rk not in sqlite_markers:
                sqlite_markers[rk] = extract_sqlite_stage_markers(
                    Path(src["path"]), rank_key=rk, max_rows=limits["max_rows"],
                )
    if events or anc.get("step_trace_time"):
        anc["breakdown"] = build_hierarchical_breakdown(
            events,
            summary_rows=(summary or {}).get("rows"),
            ancillary=anc,
            sqlite_markers_by_rank=sqlite_markers,
            anchor=spec.get("anchor"),
        )
    if not anc:
        bundle.pop("ancillary", None)
    # Event rows remain local evidence; do not return the entire trace to the host.
    bundle["event_count"] = len(events)
    bundle["event_samples"] = events[:20]
    bundle.pop("events", None)
    output_path.write_text(json.dumps({"bundle": bundle, "summary": summary}, ensure_ascii=False, default=str), encoding="utf-8")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(json.dumps({"status": "failed", "code": getattr(exc, "code", "EXTRACTION_FAILED"), "message": str(exc)}), file=sys.stderr)
        raise SystemExit(1)
