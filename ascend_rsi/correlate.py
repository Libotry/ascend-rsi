"""Bounded, read-only offline Host/CANN-to-Device correlation for one rank window.

Supports both Ascend SQLite DB (TASK/CANN_API/PYTORCH_API/CONNECTION_IDS) and
streaming Ascend PyTorch Profiler Chrome trace exports (trace_view.json).

Adapted zero-dependency correlation logic; MIT License (see THIRD_PARTY_NOTICES.md).
Copyright (c) 2026 vllm-ascend-workspace
"""
from __future__ import annotations

from bisect import bisect_right
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import sqlite3
import time
from typing import Any, Iterator

from .engine import EngineError, _check_path, _check_sqlite_readonly, _quote
from .intervals import distribution, merge_intervals

CORRELATION_SCHEMA = "va-profile-correlation/1.0"
_DEFAULT_CHUNK = 1024 * 1024
_DEADLINE_EVERY = 4096
_MAX_TRACE_EVENTS = 5_000_000


def _ms(value_ns: int | float | None) -> float | None:
    return None if value_ns is None else round(float(value_ns) / 1_000_000.0, 4)


def _ns_from_us(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = value if isinstance(value, Decimal) else Decimal(str(value).strip())
        if not num.is_finite():
            return None
        val = int((num * Decimal(1000)).to_integral_value())
        if abs(val) > (1 << 63) - 1:
            return None
        return val
    except (InvalidOperation, ValueError, OverflowError):
        return None


def gap_intervals(device_intervals: list[tuple[int, int]], start_ns: int, end_ns: int) -> list[tuple[int, int]]:
    """Compute exact device-uncovered gaps inside [start_ns, end_ns)."""
    if end_ns <= start_ns:
        return []
    clipped = [(max(start_ns, a), min(end_ns, b)) for a, b in device_intervals if b > start_ns and a < end_ns]
    merged = merge_intervals(clipped)
    if not merged:
        return [(start_ns, end_ns)]
    gaps: list[tuple[int, int]] = []
    cursor = start_ns
    for a, b in merged:
        if a > cursor:
            gaps.append((cursor, a))
        cursor = max(cursor, b)
    if cursor < end_ns:
        gaps.append((cursor, end_ns))
    return gaps


def _strict_stack(events: list[dict[str, Any]]) -> bool:
    """Crossing or equal-boundary intervals do not prove unique ancestry."""
    ordered = sorted(events, key=lambda e: (e["start_ns"], -e["end_ns"]))
    return all(
        o["start_ns"] <= i["start_ns"]
        and o["end_ns"] >= i["end_ns"]
        and (o["start_ns"], o["end_ns"]) != (i["start_ns"], i["end_ns"])
        for o, i in zip(ordered, ordered[1:])
    )


class _IntervalLookup:
    """Sorted-start / max-end segment tree for exact integer-ns containment."""

    def __init__(self, events: list[dict[str, Any]]) -> None:
        self._events = list(events)
        self._order = sorted(
            range(len(self._events)),
            key=lambda i: (self._events[i]["start_ns"], -self._events[i]["end_ns"]),
        )
        self._starts = [self._events[i]["start_ns"] for i in self._order]
        self._leaf = 1
        while self._leaf < max(1, len(self._order)):
            self._leaf *= 2
        self._max_end = [-(1 << 63)] * (2 * self._leaf)
        for pos, idx in enumerate(self._order):
            self._max_end[self._leaf + pos] = self._events[idx]["end_ns"]
        for node in range(self._leaf - 1, 0, -1):
            self._max_end[node] = max(self._max_end[2 * node], self._max_end[2 * node + 1])

    def containing(self, start_ns: int, end_ns: int) -> list[dict[str, Any]]:
        if not self._order:
            return []
        stop = bisect_right(self._starts, start_ns)
        found: list[tuple[int, dict[str, Any]]] = []
        pending = [(1, 0, self._leaf)]
        while pending:
            node, left, right = pending.pop()
            if left >= stop or self._max_end[node] < end_ns:
                continue
            if right - left == 1:
                idx = self._order[left]
                found.append((idx, self._events[idx]))
                continue
            mid = (left + right) // 2
            pending.append((2 * node + 1, mid, right))
            pending.append((2 * node, left, mid))
        found.sort(key=lambda item: item[0])
        return [ev for _, ev in found]


class _JsonStream:
    """Pure-stdlib incremental JSON array/object reader for large Chrome traces."""

    def __init__(self, path: Path, chunk_bytes: int = _DEFAULT_CHUNK) -> None:
        self._handle = path.open("r", encoding="utf-8", errors="replace")
        self._chunk = max(4096, int(chunk_bytes))
        self._buf = ""
        self._pos = 0
        self._eof = False
        self._decoder = json.JSONDecoder(parse_float=Decimal)
        self._fill()

    def close(self) -> None:
        self._handle.close()

    def __enter__(self) -> "_JsonStream":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _fill(self) -> bool:
        if self._eof:
            return False
        chunk = self._handle.read(self._chunk)
        if not chunk:
            self._eof = True
            return False
        if self._pos:
            self._buf = self._buf[self._pos:]
            self._pos = 0
        self._buf += chunk
        return True

    def _skip_ws(self) -> None:
        while True:
            n = len(self._buf)
            while self._pos < n and self._buf[self._pos] in " \t\r\n":
                self._pos += 1
            if self._pos < n or not self._fill():
                return

    def peek(self) -> str:
        self._skip_ws()
        return self._buf[self._pos] if self._pos < len(self._buf) else ""

    def value(self) -> Any:
        while True:
            self._skip_ws()
            try:
                val, end = self._decoder.raw_decode(self._buf, self._pos)
                self._pos = end
                if self._pos > 65536 or self._pos == len(self._buf):
                    self._buf = self._buf[self._pos:]
                    self._pos = 0
                return val
            except json.JSONDecodeError:
                if not self._fill():
                    raise EngineError("invalid_trace", "Malformed or truncated Chrome trace JSON") from None

    def iter_array(self) -> Iterator[Any]:
        if self.peek() != "[":
            raise EngineError("invalid_trace", "Expected '[' for Chrome trace array")
        self._pos += 1
        if self.peek() == "]":
            self._pos += 1
            return
        while True:
            yield self.value()
            ch = self.peek()
            if ch == ",":
                self._pos += 1
                continue
            if ch == "]":
                self._pos += 1
                return
            raise EngineError("invalid_trace", "Expected ',' or ']' in Chrome trace array")


def iter_trace_events(trace_path: Path, timeout_s: float = 60.0, max_events: int = _MAX_TRACE_EVENTS) -> Iterator[dict[str, Any]]:
    """Stream Chrome trace dicts from `[...]` or `{"traceEvents": [...]}` without full RAM load."""
    path = _check_path(trace_path)
    deadline = time.perf_counter() + max(1.0, float(timeout_s))
    count = 0
    with _JsonStream(path) as stream:
        ch = stream.peek()
        if ch == "[":
            for item in stream.iter_array():
                count += 1
                if count > max_events:
                    raise EngineError("limit_exceeded", "Chrome trace event limit exceeded")
                if count % _DEADLINE_EVERY == 0 and time.perf_counter() > deadline:
                    raise EngineError("timeout", f"Chrome trace stream exceeded {timeout_s:.1f}s")
                if isinstance(item, dict):
                    yield item
            return
        if ch != "{":
            raise EngineError("invalid_trace", "Chrome trace root must be JSON array or object")
        stream._pos += 1
        found = False
        if stream.peek() == "}":
            stream._pos += 1
            raise EngineError("invalid_trace", "Chrome trace object has no traceEvents")
        while True:
            key = stream.value()
            if stream.peek() != ":":
                raise EngineError("invalid_trace", "Expected ':' in Chrome trace object")
            stream._pos += 1
            if key == "traceEvents":
                found = True
                for item in stream.iter_array():
                    count += 1
                    if count > max_events:
                        raise EngineError("limit_exceeded", "Chrome trace event limit exceeded")
                    if count % _DEADLINE_EVERY == 0 and time.perf_counter() > deadline:
                        raise EngineError("timeout", f"Chrome trace stream exceeded {timeout_s:.1f}s")
                    if isinstance(item, dict):
                        yield item
            else:
                stream.value()
            sep = stream.peek()
            if sep == ",":
                stream._pos += 1
                continue
            if sep == "}":
                stream._pos += 1
                break
            raise EngineError("invalid_trace", "Expected ',' or '}' in Chrome trace object")
        if not found:
            raise EngineError("invalid_trace", "Chrome trace object missing traceEvents")


def _gap_summary(gaps: list[tuple[int, int]], min_gap_ns: int) -> dict[str, Any]:
    lens = [b - a for a, b in gaps if b > a]
    total_ns = sum(lens)
    dist = distribution(lens)
    max_ns = dist["max_ns"] or 0
    over_min = sum(1 for x in lens if x >= min_gap_ns)
    if len(lens) >= 50 and total_ns > 0 and max_ns < total_ns * 0.10:
        pattern = "many_small_gaps"
    elif lens:
        pattern = "few_large_pauses"
    else:
        pattern = "none"
    return {
        "total_gap_count": len(lens),
        "gaps_over_threshold_count": over_min,
        "total_gap_ms": _ms(total_ns),
        "gap_ms_p50": _ms(dist["p50_ns"]),
        "gap_ms_p90": _ms(dist["p90_ns"]),
        "gap_ms_max": _ms(dist["max_ns"]),
        "pattern": pattern,
    }


def _build_gap_rows(
    gaps: list[tuple[int, int]],
    host_events: list[dict[str, Any]],
    *,
    min_gap_ns: int,
    top_gaps: int,
) -> list[dict[str, Any]]:
    filtered = [g for g in gaps if (g[1] - g[0]) >= min_gap_ns]
    filtered.sort(key=lambda g: -(g[1] - g[0]))
    out = []
    for left, right in filtered[:top_gaps]:
        overlapping = [
            e for e in host_events
            if e["end_ns"] > left and e["start_ns"] < right
        ]
        # Compute how much of the device gap was covered by any recorded host event.
        host_cov_intervals = [(max(left, e["start_ns"]), min(right, e["end_ns"])) for e in overlapping]
        host_covered_ns = sum(b - a for a, b in merge_intervals(host_cov_intervals))
        # Prioritize leaf-like / shortest-enclosing or longest-overlapping non-step host calls.
        non_step = [e for e in overlapping if not str(e.get("name", "")).lower().startswith("profilerstep")]
        ranked_overlap = sorted(
            non_step,
            key=lambda e: (
                -(min(right, e["end_ns"]) - max(left, e["start_ns"])),
                e["end_ns"] - e["start_ns"],  # innermost (shorter total span) first on tie
            ),
        )
        # Prefer leaf/narrow host events over full-step outer wrappers when narrower events exist.
        gap_len = max(right - left, 1)
        narrow = [e for e in non_step if (e["end_ns"] - e["start_ns"]) <= gap_len * 20]
        source_pool = narrow if narrow else non_step
        by_name: dict[tuple[str, str], dict[str, Any]] = {}
        for e in source_pool:
            ov = min(right, e["end_ns"]) - max(left, e["start_ns"])
            if ov <= 0:
                continue
            key = (str(e.get("category", "host")), str(e.get("name", "unknown")))
            b = by_name.setdefault(key, {
                "category": key[0], "name": key[1], "count": 0, "overlap_intervals": [],
                "min_span_ns": e["end_ns"] - e["start_ns"], "max_span_ns": e["end_ns"] - e["start_ns"],
                "sample_call_stack": e.get("call_stack"),
            })
            b["count"] += 1
            b["overlap_intervals"].append((max(left, e["start_ns"]), min(right, e["end_ns"])))
            span = e["end_ns"] - e["start_ns"]
            b["min_span_ns"] = min(b["min_span_ns"], span)
            b["max_span_ns"] = max(b["max_span_ns"], span)
            if not b["sample_call_stack"] and e.get("call_stack"):
                b["sample_call_stack"] = e["call_stack"]
        top_contributors = []
        for b in by_name.values():
            cov = sum(y - x for x, y in merge_intervals(b.pop("overlap_intervals")))
            b["covered_in_gap_ns"] = cov
            b["covered_in_gap_ms"] = _ms(cov)
            b["coverage_ratio"] = round(cov / max(right - left, 1), 4)
            top_contributors.append(b)
        top_contributors.sort(key=lambda x: (-x["covered_in_gap_ns"], x["min_span_ns"]))
        # Boundary host events right before/after the gap for quick diagnosis.
        before = [e for e in non_step if e["end_ns"] <= left + 5_000_000 and e["end_ns"] >= left - 20_000_000]
        after = [e for e in non_step if e["start_ns"] >= right - 5_000_000 and e["start_ns"] <= right + 20_000_000]
        evidence = [
            {
                "category": e.get("category", "host"),
                "name": e.get("name", "unknown"),
                "start_ns": e["start_ns"],
                "end_ns": e["end_ns"],
                "duration_ms": _ms(e["end_ns"] - e["start_ns"]),
                "overlap_ms": _ms(min(right, e["end_ns"]) - max(left, e["start_ns"])),
                "tid": e.get("tid"),
                **({"call_stack": e["call_stack"][:400]} if e.get("call_stack") else {}),
            }
            for e in ranked_overlap[:10]
        ]
        out.append({
            "start_ns": left,
            "end_ns": right,
            "device_uncovered_ns": right - left,
            "device_uncovered_ms": _ms(right - left),
            "host_covered_ns": host_covered_ns,
            "host_covered_ms": _ms(host_covered_ns),
            "host_uncovered_ns": (right - left) - host_covered_ns,
            "host_uncovered_ms": _ms((right - left) - host_covered_ns),
            "host_event_count": len(non_step),
            "top_host_contributors": top_contributors[:8],
            "host_evidence": evidence,
            "boundary_before": [{"category": e.get("category"), "name": e.get("name"), "end_ns": e["end_ns"]} for e in before[-3:]],
            "boundary_after": [{"category": e.get("category"), "name": e.get("name"), "start_ns": e["start_ns"]} for e in after[:3]],
        })
    return out


def correlate_sqlite(
    db_path: Path,
    *,
    rank_key: str,
    window_id: str,
    start_ns: int,
    end_ns: int,
    min_gap_ms: float = 1.0,
    top_gaps: int = 10,
    max_calls: int = 50,
    max_rows: int = 500_000,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Correlate TASK <-> CANN_API <-> PYTORCH_API/MSTX_EVENTS in read-only SQLite."""
    started = time.perf_counter()
    path = _check_path(db_path)
    _check_sqlite_readonly(path)
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=0", uri=True, timeout=0)
        con.execute("PRAGMA query_only = ON")
        con.execute("PRAGMA trusted_schema = OFF")
        deadline = time.perf_counter() + max(1.0, float(timeout_s))

        def progress():
            return 1 if time.perf_counter() > deadline else 0

        con.set_progress_handler(progress, 10_000)

        def authorizer(action, arg1, arg2, dbname, source):
            if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION):
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_PRAGMA and str(arg1).lower() in ("table_info", "query_only", "trusted_schema"):
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        con.set_authorizer(authorizer)
        tables = {row[0].upper(): row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "TASK" not in tables:
            raise EngineError("unsupported_schema", "SQLite DB has no TASK table for correlation")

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

        limitations: list[str] = []
        # Full-table globalTaskId uniqueness check (ACLGraph replay protection).
        tc = cols(tables["TASK"])
        t_start = pick(tc, "startNs", "start_ns")
        t_end = pick(tc, "endNs", "end_ns")
        t_conn = pick(tc, "connectionId", "connection_id")
        t_gtid = pick(tc, "globalTaskId", "global_task_id")
        t_stream = pick(tc, "streamId", "stream_id")
        if not t_start or not t_end:
            raise EngineError("unsupported_schema", "TASK table requires startNs and endNs")

        gtid_counts: dict[int, int] = {}
        if t_gtid:
            for gid, cnt in con.execute(
                f"SELECT {_quote(t_gtid)}, COUNT(*) FROM {_quote(tables['TASK'])} WHERE {_quote(t_gtid)} IS NOT NULL GROUP BY {_quote(t_gtid)}"
            ):
                if isinstance(gid, int):
                    gtid_counts[gid] = int(cnt)
        ambiguous_gtids = {g for g, c in gtid_counts.items() if c > 1}
        if ambiguous_gtids:
            limitations.append(f"ACLGraph/replay protection: {len(ambiguous_gtids)} repeated globalTaskId values marked ambiguous")

        # Read window TASK rows.
        sel = [_quote(t_start), _quote(t_end), _quote(t_conn) if t_conn else "NULL",
               _quote(t_gtid) if t_gtid else "NULL", _quote(t_stream) if t_stream else "NULL"]
        tasks = []
        for idx, row in enumerate(con.execute(
            f"SELECT {', '.join(sel)} FROM {_quote(tables['TASK'])} WHERE {_quote(t_end)} > ? AND {_quote(t_start)} < ? ORDER BY {_quote(t_start)}, rowid LIMIT ?",
            (start_ns, end_ns, max_rows),
        ), 1):
            s_ns, e_ns, cid, gid, strm = row
            if isinstance(s_ns, int) and isinstance(e_ns, int) and e_ns >= s_ns:
                tasks.append({
                    "index": idx, "start_ns": s_ns, "end_ns": e_ns,
                    "connection_id": cid if isinstance(cid, int) else None,
                    "global_task_id": gid if isinstance(gid, int) else None,
                    "stream_id": None if strm is None else str(strm),
                })

        # Optional CONNECTION_IDS mapping: pytorch_conn_id -> set(cann_conn_id)
        links: dict[int, set[int]] = {}
        if "CONNECTION_IDS" in tables:
            cc = cols(tables["CONNECTION_IDS"])
            c_id = pick(cc, "id")
            c_conn = pick(cc, "connectionId", "connection_id")
            if c_id and c_conn:
                for pid, cid in con.execute(f"SELECT {_quote(c_id)}, {_quote(c_conn)} FROM {_quote(tables['CONNECTION_IDS'])} LIMIT ?", (max_rows,)):
                    if isinstance(pid, int) and isinstance(cid, int):
                        links.setdefault(pid, set()).add(cid)
        else:
            limitations.append("CONNECTION_IDS table absent; PyTorch-to-CANN fallback relies on same-tid containment only")

        def read_host_table(key: str, category: str) -> list[dict[str, Any]]:
            if key not in tables:
                limitations.append(f"{key} table absent")
                return []
            hc = cols(tables[key])
            h_name = pick(hc, "name", "eventName", "message")
            h_start = pick(hc, "startNs", "start_ns")
            h_end = pick(hc, "endNs", "end_ns")
            h_tid = pick(hc, "globalTid", "tid", "threadId")
            h_conn = pick(hc, "connectionId", "connection_id")
            if not h_name or not h_start or not h_end:
                return []
            hsel = [_quote(h_name), _quote(h_start), _quote(h_end),
                    _quote(h_tid) if h_tid else "NULL", _quote(h_conn) if h_conn else "NULL"]
            margin = 50_000_000  # 50 ms host lead margin before window start
            out = []
            for r in con.execute(
                f"SELECT {', '.join(hsel)} FROM {_quote(tables[key])} WHERE {_quote(h_end)} > ? AND {_quote(h_start)} < ? ORDER BY {_quote(h_start)}, rowid LIMIT ?",
                (start_ns - margin, end_ns, max_rows),
            ):
                nm, hs, he, tid, cid = r
                if isinstance(hs, int) and isinstance(he, int) and he >= hs:
                    out.append({
                        "category": category, "table": key, "name": decode(nm),
                        "start_ns": hs, "end_ns": he,
                        "tid": None if tid is None else str(tid),
                        "connection_id": cid if isinstance(cid, int) else None,
                    })
            return out

        cann_events = read_host_table("CANN_API", "cann_api")
        pytorch_events = read_host_table("PYTORCH_API", "pytorch_api")
        mstx_events = read_host_table("MSTX_EVENTS", "mstx")

        # Index CANN and PyTorch by explicit connection IDs and per-thread interval containment.
        cann_by_conn: dict[int, list[dict[str, Any]]] = {}
        for ev in cann_events:
            if ev["connection_id"] is not None:
                cann_by_conn.setdefault(ev["connection_id"], []).append(ev)
        pytorch_by_conn: dict[int, list[dict[str, Any]]] = {}
        pytorch_by_tid: dict[str, list[dict[str, Any]]] = {}
        for ev in pytorch_events:
            if str(ev["name"]).lower().startswith("profilerstep"):
                continue
            cid = ev["connection_id"]
            if cid is not None:
                for target in links.get(cid, set()):
                    pytorch_by_conn.setdefault(target, []).append(ev)
            if ev["tid"] is not None:
                pytorch_by_tid.setdefault(ev["tid"], []).append(ev)
        cann_lookup = _IntervalLookup(cann_events)
        pytorch_tid_lookup = {tid: _IntervalLookup(rows) for tid, rows in pytorch_by_tid.items()}

        matched = 0
        dispatch_gaps_ns: list[int] = []
        correlated_calls = []
        for task in tasks:
            cid = task["connection_id"]
            cann, cann_basis, cann_unique, cann_cands = None, None, False, 0
            if cid is not None and cid in cann_by_conn:
                cands = cann_by_conn[cid]
                cann, cann_basis, cann_unique, cann_cands = cands[0], "connection_ids", len(cands) == 1, len(cands)
            else:
                cands = cann_lookup.containing(task["start_ns"], task["end_ns"])
                if cands:
                    cann, cann_basis, cann_unique, cann_cands = cands[0], "cann_interval_contains_task", len(cands) == 1, len(cands)

            pt, pt_basis, pt_unique, pt_cands = None, None, False, 0
            lookup_cid = cid if cid is not None else (cann["connection_id"] if cann else None)
            if lookup_cid is not None and lookup_cid in pytorch_by_conn:
                cands = pytorch_by_conn[lookup_cid]
                pt, pt_basis, pt_unique, pt_cands = cands[0], "connection_ids", len(cands) == 1, len(cands)
            elif cann is not None and cann["tid"] in pytorch_tid_lookup:
                contained = pytorch_tid_lookup[cann["tid"]].containing(cann["start_ns"], cann["end_ns"])
                if contained:
                    pt = max(contained, key=lambda e: (e["start_ns"], -e["end_ns"]))
                    pt_basis, pt_unique, pt_cands = "same_global_tid_containment", _strict_stack(contained), len(contained)

            anchor = cann or pt
            if anchor is not None:
                matched += 1
                gap_ns = max(0, task["start_ns"] - anchor["end_ns"])
                if (cann is not None and cann_unique) or (cann is None and pt_unique):
                    dispatch_gaps_ns.append(gap_ns)
            else:
                gap_ns = None
            gid = task["global_task_id"]
            if len(correlated_calls) < max_calls:
                correlated_calls.append({
                    "task_index": task["index"],
                    "start_ns": task["start_ns"], "end_ns": task["end_ns"],
                    "stream_id": task["stream_id"],
                    "global_task_id": gid,
                    "ambiguous_global_task_id": gid in ambiguous_gtids if gid is not None else False,
                    "cann": None if cann is None else {"name": cann["name"], "start_ns": cann["start_ns"], "end_ns": cann["end_ns"]},
                    "pytorch": None if pt is None else {"name": pt["name"], "start_ns": pt["start_ns"], "end_ns": pt["end_ns"]},
                    "basis": {"cann": cann_basis, "pytorch": pt_basis},
                    "unique": {"cann": cann_unique, "pytorch": pt_unique},
                    "candidate_counts": {"cann": cann_cands, "pytorch": pt_cands},
                    "host_dispatch_gap_ms": _ms(gap_ns),
                })

        host_all = [*pytorch_events, *mstx_events, *cann_events]
        gaps = gap_intervals([(t["start_ns"], t["end_ns"]) for t in tasks], start_ns, end_ns)
        min_gap_ns = int(max(0.0, min_gap_ms) * 1_000_000)
        gap_rows = _build_gap_rows(gaps, host_all, min_gap_ns=min_gap_ns, top_gaps=top_gaps)
        dist = distribution(dispatch_gaps_ns)
        total = len(tasks)
        return {
            "schema_version": CORRELATION_SCHEMA,
            "backend": "sqlite",
            "source_path": path.name,
            "rank_key": rank_key,
            "window": {"window_id": window_id, "start_ns": start_ns, "end_ns": end_ns, "duration_ms": _ms(end_ns - start_ns)},
            "gap_summary": _gap_summary(gaps, min_gap_ns),
            "host_summary": {
                "tables": {"TASK": total, "CANN_API": len(cann_events), "PYTORCH_API": len(pytorch_events),
                           "MSTX_EVENTS": len(mstx_events), "CONNECTION_IDS": len(links)},
                "selected_task_count": total,
                "matched_task_count": matched,
                "unmatched_task_count": total - matched,
                "unmatched_ratio": round((total - matched) / total, 6) if total else None,
                "dispatch_gap_ms_p50": _ms(dist["p50_ns"]),
                "dispatch_gap_ms_p90": _ms(dist["p90_ns"]),
                "dispatch_gap_ms_max": _ms(dist["max_ns"]),
                "dispatch_gap_basis": "max(0, task.start_ns - associated_host.end_ns) for uniquely associated tasks",
            },
            "aclgraph": {
                "global_task_id_unique_required": True,
                "ambiguous_count": len(ambiguous_gtids),
                "ambiguous_global_task_ids": sorted(ambiguous_gtids)[:32],
            },
            "device_gaps": gap_rows,
            "correlated_calls": correlated_calls,
            "limitations": list(dict.fromkeys(limitations)),
            "query_elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
        }
    except sqlite3.Error as exc:
        raise EngineError("invalid_database", f"SQLite correlation failed: {exc}") from None
    finally:
        if con is not None:
            con.set_progress_handler(None, 0)
            con.close()


def correlate_trace(
    trace_path: Path,
    device_intervals: list[tuple[int, int]],
    *,
    rank_key: str,
    window_id: str,
    start_ns: int,
    end_ns: int,
    min_gap_ms: float = 1.0,
    top_gaps: int = 10,
    max_calls: int = 50,
    timeout_s: float = 90.0,
) -> dict[str, Any]:
    """Stream-correlate Host python_function/cpu_op/enqueue/dequeue & flow edges in trace_view.json."""
    started = time.perf_counter()
    path = _check_path(trace_path)
    gaps = gap_intervals(device_intervals, start_ns, end_ns)
    min_gap_ns = int(max(0.0, min_gap_ms) * 1_000_000)
    target_gaps = sorted([g for g in gaps if (g[1] - g[0]) >= min_gap_ns], key=lambda g: -(g[1] - g[0]))[:top_gaps]
    # Keep host events overlapping any target gap (with 20 ms boundary margin) to bound RAM cleanly.
    gap_windows = [(a - 20_000_000, b + 20_000_000) for a, b in target_gaps]
    merged_gap_windows = merge_intervals(gap_windows)

    def overlaps_target_gaps(s: int, e: int) -> bool:
        for ga, gb in merged_gap_windows:
            if e > ga and s < gb:
                return True
        return False

    host_events: list[dict[str, Any]] = []
    flow_host_ops: list[dict[str, Any]] = []
    # Flow endpoints for HostToDevice / async_npu / async_task_queue launch latency
    h2d_start: dict[str, tuple[int, str | None]] = {}
    h2d_end: dict[str, int] = {}
    async_npu_start: dict[str, tuple[int, str | None]] = {}
    async_npu_end: dict[str, int] = {}
    queue_start: dict[str, int] = {}
    queue_end: dict[str, int] = {}
    category_counts: dict[str, int] = {}
    host_window_totals: dict[tuple[str, str], dict[str, Any]] = {}
    total_trace_events = 0
    margin = 50_000_000

    for ev in iter_trace_events(path, timeout_s=timeout_s):
        total_trace_events += 1
        ph = ev.get("ph", "")
        cat = str(ev.get("cat") or "")
        ts_ns = _ns_from_us(ev.get("ts"))
        if ts_ns is None:
            continue
        if ph in ("s", "f"):
            fid = str(ev.get("id", ""))
            if not fid:
                continue
            tid_val = None if ev.get("tid") is None else str(ev.get("tid"))
            if cat == "HostToDevice":
                if ph == "s":
                    h2d_start[fid] = (ts_ns, tid_val)
                else:
                    h2d_end[fid] = ts_ns
            elif cat == "async_npu":
                if ph == "s":
                    async_npu_start[fid] = (ts_ns, tid_val)
                else:
                    async_npu_end[fid] = ts_ns
            elif cat == "async_task_queue":
                if ph == "s":
                    queue_start[fid] = ts_ns
                else:
                    queue_end[fid] = ts_ns
            continue
        if ph != "X":
            continue
        dur_ns = _ns_from_us(ev.get("dur"))
        if dur_ns is None or dur_ns < 0:
            continue
        ev_end = ts_ns + dur_ns
        if ev_end <= start_ns - margin or ts_ns >= end_ns + margin:
            continue
        if cat in ("python_function", "cpu_op", "enqueue", "dequeue"):
            category_counts[cat] = category_counts.get(cat, 0) + 1
            name = str(ev.get("name") or "unknown")
            args = ev.get("args") if isinstance(ev.get("args"), dict) else {}
            cstack = args.get("Call stack")
            tid_s = None if ev.get("tid") is None else str(ev.get("tid"))
            if cat in ("cpu_op", "enqueue", "dequeue") and not name.lower().startswith("profilerstep"):
                bucket = host_window_totals.setdefault((cat, name), {"category": cat, "name": name, "count": 0, "duration_ns": 0, "max_ns": 0})
                bucket["count"] += 1
                bucket["duration_ns"] += dur_ns
                if dur_ns > bucket["max_ns"]:
                    bucket["max_ns"] = dur_ns
                if len(flow_host_ops) < 50_000:
                    flow_host_ops.append({
                        "category": cat, "name": name, "start_ns": ts_ns, "end_ns": ev_end,
                        "tid": tid_s, "call_stack": str(cstack)[:600] if cstack else None,
                    })
            if merged_gap_windows and overlaps_target_gaps(ts_ns, ev_end) and len(host_events) < 250_000:
                host_events.append({
                    "category": cat,
                    "name": name,
                    "start_ns": ts_ns,
                    "end_ns": ev_end,
                    "tid": tid_s,
                    "call_stack": str(cstack)[:600] if cstack else None,
                })

    # Compute flow latencies within the window and correlate slowest flows to Host ops.
    flow_records: list[tuple[str, str, int, int, str | None]] = []
    h2d_lat_ns: list[int] = []
    for fid, end in h2d_end.items():
        if fid in h2d_start and start_ns <= end <= end_ns:
            s_ns, s_tid = h2d_start[fid]
            h2d_lat_ns.append(max(0, end - s_ns))
            flow_records.append(("HostToDevice", fid, s_ns, end, s_tid))
    torch_to_npu_ns: list[int] = []
    for fid, end in async_npu_end.items():
        if fid in async_npu_start and start_ns <= end <= end_ns:
            s_ns, s_tid = async_npu_start[fid]
            torch_to_npu_ns.append(max(0, end - s_ns))
            flow_records.append(("async_npu", fid, s_ns, end, s_tid))
    queue_lat_ns = [
        max(0, end - queue_start[fid])
        for fid, end in queue_end.items()
        if fid in queue_start and start_ns - margin <= end <= end_ns
    ]

    flow_lookup_by_tid: dict[str, _IntervalLookup] = {}
    tmp_by_tid: dict[str, list[dict[str, Any]]] = {}
    for op in flow_host_ops:
        if op["tid"] is not None:
            tmp_by_tid.setdefault(op["tid"], []).append(op)
    for tid_k, ops in tmp_by_tid.items():
        flow_lookup_by_tid[tid_k] = _IntervalLookup(ops)
    global_flow_lookup = _IntervalLookup(flow_host_ops)

    correlated_calls: list[dict[str, Any]] = []
    flow_records.sort(key=lambda r: -(r[3] - r[2]))
    for fcat, fid, s_ns, e_ns, s_tid in flow_records[:max_calls]:
        cands: list[dict[str, Any]] = []
        if s_tid is not None and s_tid in flow_lookup_by_tid:
            cands = flow_lookup_by_tid[s_tid].containing(s_ns, s_ns)
        if not cands:
            cands = global_flow_lookup.containing(s_ns, s_ns)
        best = min(cands, key=lambda c: c["end_ns"] - c["start_ns"]) if cands else None
        correlated_calls.append({
            "source": "flow_correlation",
            "flow_category": fcat,
            "flow_id": fid,
            "launch_ns": s_ns,
            "device_start_ns": e_ns,
            "launch_latency_ms": _ms(max(0, e_ns - s_ns)),
            "tid": s_tid,
            "host_op": {
                "category": best["category"],
                "name": best["name"],
                "start_ns": best["start_ns"],
                "end_ns": best["end_ns"],
                **({"call_stack": best["call_stack"][:400]} if best.get("call_stack") else {}),
            } if best else None,
        })

    h2d_dist = distribution(h2d_lat_ns)
    t2n_dist = distribution(torch_to_npu_ns)
    q_dist = distribution(queue_lat_ns)

    gap_rows = _build_gap_rows(target_gaps, host_events, min_gap_ns=min_gap_ns, top_gaps=top_gaps)
    if not correlated_calls and gap_rows:
        for ev in gap_rows[0].get("host_evidence") or []:
            correlated_calls.append({
                "source": "gap_boundary",
                "flow_category": None,
                "flow_id": None,
                "launch_ns": ev["start_ns"],
                "device_start_ns": None,
                "launch_latency_ms": ev["duration_ms"],
                "tid": ev.get("tid"),
                "host_op": {
                    "category": ev["category"],
                    "name": ev["name"],
                    "start_ns": ev["start_ns"],
                    "end_ns": ev["end_ns"],
                    **({"call_stack": ev["call_stack"]} if ev.get("call_stack") else {}),
                },
            })
            if len(correlated_calls) >= max_calls:
                break
    cpu_op_total_ns = sum(v["duration_ns"] for (cat, _), v in host_window_totals.items() if cat == "cpu_op")
    top_host_ops = sorted(host_window_totals.values(), key=lambda x: -x["duration_ns"])[:15]
    for item in top_host_ops:
        item["duration_ms"] = _ms(item["duration_ns"])
        item["max_ms"] = _ms(item["max_ns"])

    limitations = [
        "Chrome trace Host/Python timestamps and NPU timestamps rely on profiler export alignment; OS kernel scheduling (ftrace) is not present",
        "Host-event gap coverage shows what was recorded on Python/PyTorch/CANN threads during device gaps; unrecorded host_uncovered_ms may indicate C/C++ wait, GIL/lock, GC, or OS preemption",
    ]
    return {
        "schema_version": CORRELATION_SCHEMA,
        "backend": "chrome_trace",
        "source_path": path.name,
        "rank_key": rank_key,
        "window": {"window_id": window_id, "start_ns": start_ns, "end_ns": end_ns, "duration_ms": _ms(end_ns - start_ns)},
        "gap_summary": _gap_summary(gaps, min_gap_ns),
        "host_summary": {
            "total_trace_events_scanned": total_trace_events,
            "host_category_counts": category_counts,
            "cpu_op_total_ms": _ms(cpu_op_total_ns),
            "host_to_device_flows": len(h2d_lat_ns),
            "host_to_device_ms_p50": _ms(h2d_dist["p50_ns"]),
            "host_to_device_ms_p90": _ms(h2d_dist["p90_ns"]),
            "host_to_device_ms_max": _ms(h2d_dist["max_ns"]),
            "torch_to_npu_flows": len(torch_to_npu_ns),
            "torch_to_npu_ms_p50": _ms(t2n_dist["p50_ns"]),
            "torch_to_npu_ms_p90": _ms(t2n_dist["p90_ns"]),
            "torch_to_npu_ms_max": _ms(t2n_dist["max_ns"]),
            "async_queue_flows": len(queue_lat_ns),
            "async_queue_ms_p50": _ms(q_dist["p50_ns"]),
            "async_queue_ms_max": _ms(q_dist["max_ns"]),
            "top_host_ops": top_host_ops,
        },
        "device_gaps": gap_rows,
        "correlated_calls": correlated_calls,
        "limitations": limitations,
        "query_elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
    }
