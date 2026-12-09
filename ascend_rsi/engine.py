"""Bounded, stdlib-only, read-only profiling evidence and interval accounting.

Only explicit unit-bearing timestamps are interpreted. No network, collection,
SQL supplied by a caller, Host/PMU correlation, or cross-rank clock inference.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from decimal import Decimal, DecimalException, localcontext

from .intervals import distribution, subtract_length, union_length


class EngineError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


_DEFAULTS = {"max_files": 512, "max_rows": 200_000, "max_depth": 12,
             "max_bytes": 2_147_483_648, "max_entries": 20_000,
             "max_field_bytes": 1_048_576, "max_sql_steps": 20_000_000}
_UNITS = {"ns": Decimal(1), "us": Decimal(1000), "ms": Decimal(1_000_000),
          "s": Decimal(1_000_000_000)}


def _norm(value):
    return re.sub(r"[^a-z0-9]", "", str(value).lower().replace("μ", "u").replace("µ", "u"))


def _pick(row, *names, default=None):
    for name in names:
        key = _norm(name)
        if key in row and row[key] not in (None, ""):
            return row[key]
    return default


def _integer(value, field):
    try:
        if isinstance(value, (bool, float)):
            raise ValueError()
        number = Decimal(str(value))
        if not number.is_finite() or abs(number) > 2**63 - 1 or number != number.to_integral_value():
            raise ValueError()
        return int(number)
    except (DecimalException, ValueError, OverflowError):
        raise EngineError("invalid_time", f"{field} is not an exact signed-64-bit integer") from None


def _ns(value, unit):
    try:
        text = str(value)
        # More than 128 significant input characters are not credible timestamp
        # evidence; rejecting them also bounds decimal arithmetic on hostile CSV.
        if len(text) > 128:
            raise ValueError()
        with localcontext() as context:
            context.prec = 160
            number = Decimal(text) * _UNITS[unit]
            if not number.is_finite() or abs(number) > 2**63 - 1 or number != number.to_integral_value():
                raise ValueError()
            return int(number)
    except (DecimalException, KeyError, ValueError, OverflowError):
        raise EngineError("invalid_time", "Timestamp cannot be represented as exact signed-64-bit nanoseconds") from None


def _unit(column):
    text = str(column).lower().replace("μ", "u").replace("µ", "u")
    found = re.search(r"(?:\(|\[|_|\s)(ns|us|ms|s)(?:\)|\]|$)", text)
    if found:
        return found.group(1)
    for suffix in ("ns", "us", "ms"):
        if text.endswith(suffix):
            return suffix
    return None


def _kind(value, name=""):
    value = str(value or "").lower()
    if value in ("compute", "communication", "fused", "unknown"):
        return value
    text = (value + " " + name).lower()
    if "fused" in text and any(k in text for k in ("comm", "allreduce", "alltoall", "allgather")):
        return "fused"
    if any(k in text for k in ("hccl", "hcom_", "communication", "allreduce", "all_reduce", "allgather", "all_gather", "alltoall", "reduce_scatter", "all_to_all", "reducescatter")):
        return "communication"
    if value in ("aicore", "aiv", "aic", "aicpu", "ai_core", "ai_vector_core", "ai_cube", "aiv_core", "mix_aic", "mix_aiv", "mix_aic_core", "mix_aiv_core", "vector", "vector_core", "cube"):
        return "compute"
    return "unknown"


def _identity(path, fallback=("unknown", "unknown")):
    text = str(path).replace("\\", "/")
    node = re.search(r"(?:^|/)(?:node|host)[_-]([\w.-]+)(?:/|$)", text, re.I)
    rank = re.search(r"(?:^|/|_)(?:rank|device)[_-]?(\d+)(?=[_/\-.]|$)", text, re.I)
    return (node.group(1) if node else fallback[0], rank.group(1) if rank else fallback[1])


def _row_identity(source, row):
    node = str(_pick(row, "node_id", "nodeId", default=source["node_id"]))
    rank = str(_pick(row, "rank_id", "rankId", "rank", default=source["rank_id"]))
    if ":" in node or ":" in rank:
        raise EngineError("unsupported_schema", "Node/rank identifiers cannot contain ':'")
    return node, rank


def _compatible_keys(left, right):
    """Unknown rank/node evidence cannot prove that two sources are disjoint."""
    return all(a == b or "unknown" in (a, b) for a, b in zip(left.split(":"), right.split(":")))


_PMU_FIELDS = (
    "aic_mac_ratio", "aic_mte1_ratio", "aic_mte2_ratio", "aic_fixpipe_ratio", "aic_scalar_ratio",
    "aiv_vec_ratio", "aiv_mte2_ratio", "aiv_mte3_ratio", "aiv_scalar_ratio",
    "cube_utilization", "aicore_timeus", "aiv_timeus", "waittimeus", "taskwaittimeus",
)


def _float_or_none(value):
    if value in (None, "", "N/A", "nan", "NaN"):
        return None
    try:
        v = float(str(value).strip())
        return v if v == v and abs(v) != float("inf") else None
    except ValueError:
        return None


def _extract_pmu(row):
    pmu = {}
    for key in _PMU_FIELDS:
        val = _float_or_none(row.get(_norm(key)))
        if val is not None:
            pmu[key] = val
    core = _pick(row, "accelerator_core", "task_type", "taskType", default=None)
    if core:
        pmu["core"] = str(core)
    op_type = _pick(row, "type", "op_type", default=None)
    if op_type:
        pmu["op_type"] = str(op_type)
    return pmu or None


def _event(source, row, index, start, end, *, name=None, kind=None):
    if end < start or any(abs(value) > 2**63 - 1 for value in (start, end)):
        raise EngineError("invalid_time", "Event timestamps are reversed or exceed signed-64-bit nanoseconds")
    node, rank = _row_identity(source, row)
    event_name = str(name if name is not None else _pick(row, "name", "op_name", "opName", "kernel_name", default="unknown"))
    category = kind if kind is not None else _pick(row, "kind", "task_type", "taskType", "accelerator_core", "op_type", "type")
    ev = {"source_id": source["source_id"], "event_id": str(_pick(row, "event_id", "id", default=index)),
          "locator": f"{source['relative_locator']}#row={index}", "rank_key": f"{node}:{rank}",
          "node_id": node, "rank_id": rank, "role": str(_pick(row, "role", default="unknown")),
          "step": str(_pick(row, "step", "step_id", "iteration_id", default="unknown")),
          "stream_id": str(_pick(row, "stream_id", "streamId", default="unknown")),
          "start_ns": start, "end_ns": end, "name": event_name,
          "kind": _kind(category, event_name),
          "shape": str(_pick(row, "shape", "input_shapes", "inputShapes", default="unknown")),
          "dtype": str(_pick(row, "dtype", "input_data_types", "inputDataTypes", default="unknown")),
          "format": str(_pick(row, "format", "input_formats", "inputFormats", default="unknown")),
          "activity": str(_pick(row, "activity", default="device")),
          "clock_domain": str(_pick(row, "clock_domain", default=source["source_id"]))}
    pmu = _extract_pmu(row)
    if pmu:
        ev["pmu"] = pmu
    return ev


def _limits(provided):
    limits = dict(_DEFAULTS)
    if provided:
        for key, value in provided.items():
            if key not in limits or isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise EngineError("invalid_limits", f"Invalid resource limit: {key}")
            limits[key] = value
    return limits


def _check_path(path):
    # Check every component before resolving: resolution alone would hide symlinks.
    absolute = Path(os.path.abspath(path))
    for part in (absolute, *absolute.parents):
        try:
            info = part.lstat()
        except OSError as exc:
            raise EngineError("input_unreadable", str(exc)) from None
        if stat.S_ISLNK(info.st_mode) or (getattr(info, "st_file_attributes", 0) & 0x400):
            raise EngineError("symlink_input", "Symbolic links and reparse points are not followed")
    return absolute


def _ascend_pt_identity(pt_dir: Path):
    """Extract node prefix and rank_id from an *_ascend_pt capture directory."""
    name = pt_dir.name
    node = "unknown"
    m = re.match(r"^(.+?)_\d+_\d+_ascend_pt$", name, re.I)
    if m and ":" not in m.group(1):
        node = m.group(1)
    rank = "unknown"
    try:
        with os.scandir(pt_dir) as it:
            for entry in it:
                pm = re.match(r"^profiler_info_(\d+)\.json$", entry.name, re.I)
                if pm:
                    rank = pm.group(1)
                    break
    except OSError:
        pass
    return node, rank


def _is_inventory_only_file(path: Path, size_bytes: int) -> bool:
    suffix = path.suffix.lower()
    stem = path.stem.lower()
    if suffix == ".safetensors":
        return True
    if suffix == ".json":
        if stem in ("communication", "communication_matrix", "profiler_metadata", "cluster_communication", "cluster_communication_matrix", "communication_group", "config") or stem.startswith("profiler_info_"):
            return size_bytes > 64 * 1024 * 1024
        return True
    if suffix == ".csv":
        if not any(stem.startswith(p) for p in (
            "kernel_details", "op_summary", "op_statistic", "step_trace", "api_statistic", "hccl_statistic",
            "memory_record", "operator_memory", "npu_module_mem", "memscope_dump", "memory_compare", "cluster_step_trace_time",
        )):
            return True
    return False


def _scan(roots, limits):
    paths = []
    seen = set()
    entries = 0
    total_bytes = 0
    pt_cache = {}
    for root_text in roots:
        root = _check_path(root_text)
        base = root if root.is_dir() else root.parent
        pending = [(root, 0)]
        while pending:
            path, depth = pending.pop()
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or (getattr(info, "st_file_attributes", 0) & 0x400):
                raise EngineError("symlink_input", "Symbolic links and reparse points are not followed")
            if stat.S_ISDIR(info.st_mode):
                if depth > limits["max_depth"]:
                    raise EngineError("limit_exceeded", "Directory depth limit exceeded")
                with os.scandir(path) as iterator:
                    for entry in iterator:
                        entries += 1
                        if entries > limits["max_entries"]:
                            raise EngineError("limit_exceeded", "Directory entry limit exceeded")
                        pending.append((Path(entry.path), depth + 1))
                continue
            if not stat.S_ISREG(info.st_mode):
                raise EngineError("unsupported_input", "Input contains a non-regular file")
            suf = path.suffix.lower()
            is_advisor_xlsx = suf == ".xlsx" and any(k in path.stem.lower() for k in ("advisor", "mstt"))
            if suf not in (".db", ".sqlite", ".sqlite3", ".csv", ".json", ".yaml", ".yml", ".ini", ".cfg", ".safetensors") and not is_advisor_xlsx:
                continue
            key = os.path.normcase(str(path))
            if key in seen:
                continue
            seen.add(key)
            inventory_only = _is_inventory_only_file(path, info.st_size)
            if not inventory_only:
                total_bytes += info.st_size
            if len(paths) >= limits["max_files"] or total_bytes > limits["max_bytes"]:
                raise EngineError("limit_exceeded", "Source count or size limit exceeded")
            # An *_ascend_pt folder or PROF_* folder is an explicit capture boundary.
            capture = base
            pt_dir = None
            for part in path.parents:
                if part == base.parent:
                    break
                lname = part.name.lower()
                if lname.endswith("_ascend_pt"):
                    capture = part
                    pt_dir = part
                    break
                if part.name.upper().startswith("PROF_") and capture == base:
                    capture = part
            node, rank = _identity(path.relative_to(base))
            if rank == "unknown":
                node, rank = _identity(base, (node, rank))
            if pt_dir is not None and (node == "unknown" or rank == "unknown"):
                if pt_dir not in pt_cache:
                    pt_cache[pt_dir] = _ascend_pt_identity(pt_dir)
                pt_node, pt_rank = pt_cache[pt_dir]
                if node == "unknown":
                    node = pt_node
                if rank == "unknown":
                    rank = pt_rank
            relative = path.relative_to(base).as_posix()
            fingerprint = f"{path}|{info.st_size}|{info.st_mtime_ns}"
            source = {"path": str(path), "relative_locator": relative,
                      "format": "sqlite" if path.suffix.lower() in (".db", ".sqlite", ".sqlite3") else path.suffix[1:].lower(),
                      "size_bytes": info.st_size, "mtime_ns": str(info.st_mtime_ns),
                      "identity_strength": "metadata", "source_id": hashlib.sha256(fingerprint.encode()).hexdigest()[:24],
                      "node_id": node, "rank_id": rank, "rank_key": f"{node}:{rank}",
                      "capture_id": hashlib.sha256(str(capture).encode()).hexdigest()[:16]}
            paths.append(source)
    return sorted(paths, key=lambda s: s["path"])


class _Budget:
    def __init__(self, limits):
        self.limits = limits
        self.rows = 0

    def use(self):
        self.rows += 1
        if self.rows > self.limits["max_rows"]:
            raise EngineError("limit_exceeded", "Total row limit exceeded")


def _quote(identifier):
    return '"' + identifier.replace('"', '""') + '"'


def _check_sqlite_readonly(path: Path) -> None:
    with path.open("rb") as handle:
        header = handle.read(100)
    if len(header) < 100 or header[:16] != b"SQLite format 3\x00":
        raise EngineError("invalid_database", "Invalid SQLite header")
    if header[18] != 1 or header[19] != 1:
        raise EngineError("unsafe_database", "WAL or unsupported SQLite read/write header mode")
    if any(os.path.lexists(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")):
        raise EngineError("unsafe_database", "SQLite sidecar present; use a closed, checkpointed copy")


def _database(source, budget):
    path = _check_path(source["path"])
    _check_sqlite_readonly(path)
    connection = None
    try:
        connection = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
        connection.enable_load_extension(False)
        connection.execute("PRAGMA query_only=ON")
        if hasattr(connection, "setlimit"):
            connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, budget.limits["max_field_bytes"])
            connection.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 256)
        allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ}
        def authorize(action, arg1, arg2, db, trigger):
            if action in allowed:
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_PRAGMA and arg1 == "table_info":
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY
        connection.set_authorizer(authorize)
        steps = 0
        def progress():
            nonlocal steps
            steps += 1000
            return int(steps > budget.limits["max_sql_steps"])
        connection.set_progress_handler(progress, 1000)
        objects = connection.execute("SELECT name,type FROM sqlite_master LIMIT 257").fetchall()
        if len(objects) > 256:
            raise EngineError("limit_exceeded", "SQLite schema object limit exceeded")
        tables = {str(name).upper(): str(name) for name, kind in objects if kind == "table"}
        def rows(table):
            cursor = connection.execute("SELECT * FROM " + _quote(table))
            names = [_norm(item[0]) for item in cursor.description]
            if len(set(names)) != len(names):
                raise EngineError("unsupported_schema", "Ambiguous normalized database columns")
            for index, values in enumerate(cursor, 1):
                budget.use()
                yield index, dict(zip(names, values))
        def columns(table):
            return {_norm(item[1]) for item in connection.execute("PRAGMA table_info(" + _quote(table) + ")")}
        events = []
        notes = []
        if "TASK" in tables:
            if not {"TASK", "COMPUTE_TASK_INFO", "STRING_IDS"} <= tables.keys():
                raise EngineError("unsupported_schema", "TASK requires COMPUTE_TASK_INFO and STRING_IDS")
            if not {"startns", "endns", "globaltaskid"} <= columns(tables["TASK"]):
                raise EngineError("unsupported_schema", "Unsupported TASK timing schema")
            if "globaltaskid" not in columns(tables["COMPUTE_TASK_INFO"]):
                raise EngineError("unsupported_schema", "Missing COMPUTE_TASK_INFO.globalTaskId")
            if not {"id", "value"} <= columns(tables["STRING_IDS"]):
                raise EngineError("unsupported_schema", "Unsupported STRING_IDS schema")
            strings = {}
            duplicate_strings = set()
            for _, row in rows(tables["STRING_IDS"]):
                key = row["id"]
                if not isinstance(row["value"], str):
                    raise EngineError("unsupported_schema", "STRING_IDS.value must be text")
                if key in strings:
                    duplicate_strings.add(key)
                strings[key] = row["value"]
            for key in duplicate_strings:
                strings.pop(key, None)
            compute = {}
            ambiguous = set()
            for _, row in rows(tables["COMPUTE_TASK_INFO"]):
                key = row["globaltaskid"]
                if key in compute:
                    ambiguous.add(key)
                compute[key] = row
            for key in ambiguous:
                compute.pop(key, None)
            tasks = list(rows(tables["TASK"]))
            task_counts = {}
            for _, row in tasks:
                key = row["globaltaskid"]
                task_counts[key] = task_counts.get(key, 0) + 1
            for index, row in tasks:
                key = row["globaltaskid"]
                metadata = compute.get(key, {}) if task_counts[key] == 1 else {}
                merged = dict(row)
                for field, value in metadata.items():
                    if field in ("name", "opname", "inputshapes", "inputdatatypes", "inputformats", "tasktype"):
                        merged[field] = strings.get(value, "unknown") if isinstance(value, int) else value
                start = _integer(row["startns"], "startNs")
                end = _integer(row["endns"], "endNs")
                event = _event(source, merged, index, start, end)
                if not metadata:
                    event["name"] = "unknown"
                    event["shape"] = event["dtype"] = event["format"] = "unknown"
                event["locator"] = f"{source['relative_locator']}#TASK:row={index}"
                events.append(event)
            if ambiguous or any(count > 1 for count in task_counts.values()):
                notes.append("Duplicate globalTaskId: ambiguous metadata left unknown; no many-to-many JOIN")
            notes.append("Host/PMU correlations are not inferred")
        elif "EVENTS" in tables:
            required = {"startns", "endns"}
            if not required <= columns(tables["EVENTS"]):
                raise EngineError("unsupported_schema", "events table requires start_ns and end_ns")
            for index, row in rows(tables["EVENTS"]):
                events.append(_event(source, row, index, _integer(row["startns"], "start_ns"), _integer(row["endns"], "end_ns")))
        else:
            raise EngineError("unsupported_schema", "No supported offline timeline table")
        # Timeline does not prove complete communication coverage.
        return events, [], notes
    except sqlite3.Error as exc:
        raise EngineError("invalid_database", f"Read-only SQLite validation failed: {exc}") from None
    finally:
        if connection is not None:
            connection.close()


def _ancillary_json(source):
    """Parse small structured Ascend metadata/communication JSONs boundedly."""
    path = Path(source["path"])
    stem = path.stem.lower()
    if source["size_bytes"] > 32 * 1024 * 1024:
        return None
    if not (stem in ("communication", "communication_matrix", "profiler_metadata") or stem.startswith("profiler_info_")):
        return None
    try:
        data = json.loads(_check_path(source["path"]).read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if stem.startswith("profiler_info_"):
        cfg = data.get("config") or {}
        common = cfg.get("common_config") or {}
        exp = cfg.get("experimental_config") or {}
        return ("profiler_info", {
            "source_id": source["source_id"], "rank_key": source["rank_key"], "capture_id": source["capture_id"],
            "rank_id": data.get("rank_id"), "activities": common.get("activities"),
            "schedule": common.get("schedule"), "profiler_level": exp.get("_profiler_level"),
            "aic_metrics": exp.get("_aic_metrics"), "export_type": exp.get("_export_type"),
            "with_stack": common.get("with_stack"), "record_shapes": common.get("record_shapes"),
            "profile_memory": common.get("profile_memory"),
            "start_info": data.get("start_info"), "end_info": data.get("end_info"),
        })
    if stem == "communication":
        by_op_type = {}
        top_ops = []
        total_elapse = total_transit = total_wait = total_sync = total_idle = 0.0
        steps = []
        for step_name, groups in data.items():
            if not isinstance(groups, dict):
                continue
            steps.append(step_name)
            for gtype in ("collective", "p2p"):
                ops = groups.get(gtype)
                if not isinstance(ops, dict):
                    continue
                for op_name, detail in ops.items():
                    if not isinstance(detail, dict) or op_name.lower().startswith("total op info"):
                        continue
                    tinfo = detail.get("Communication Time Info") or {}
                    binfo = detail.get("Communication Bandwidth Info") or {}
                    elapse = _float_or_none(tinfo.get("Elapse Time(ms)")) or 0.0
                    transit = _float_or_none(tinfo.get("Transit Time(ms)")) or 0.0
                    wait = _float_or_none(tinfo.get("Wait Time(ms)")) or 0.0
                    sync = _float_or_none(tinfo.get("Synchronization Time(ms)")) or 0.0
                    idle = _float_or_none(tinfo.get("Idle Time(ms)")) or 0.0
                    total_elapse += elapse; total_transit += transit
                    total_wait += wait; total_sync += sync; total_idle += idle
                    base_op = re.sub(r"__.*$", "", op_name.split("@", 1)[0])
                    bucket = by_op_type.setdefault(base_op, {"op_type": base_op, "group": gtype, "count": 0,
                        "elapse_ms": 0.0, "transit_ms": 0.0, "wait_ms": 0.0, "sync_ms": 0.0, "idle_ms": 0.0,
                        "hccs_size_mb": 0.0, "hccs_transit_ms": 0.0, "rdma_size_mb": 0.0, "rdma_transit_ms": 0.0})
                    bucket["count"] += 1
                    bucket["elapse_ms"] += elapse; bucket["transit_ms"] += transit
                    bucket["wait_ms"] += wait; bucket["sync_ms"] += sync; bucket["idle_ms"] += idle
                    for tr, pfx in (("HCCS", "hccs"), ("RDMA", "rdma")):
                        ti = binfo.get(tr) or {}
                        bucket[f"{pfx}_size_mb"] += _float_or_none(ti.get("Transit Size(MB)")) or 0.0
                        bucket[f"{pfx}_transit_ms"] += _float_or_none(ti.get("Transit Time(ms)")) or 0.0
                    top_ops.append({"step": step_name, "op_name": op_name, "group": gtype,
                                    "elapse_ms": round(elapse, 4), "transit_ms": round(transit, 4),
                                    "wait_ms": round(wait, 4), "sync_ms": round(sync, 4), "idle_ms": round(idle, 4),
                                    "hccs_mb": round(_float_or_none((binfo.get("HCCS") or {}).get("Transit Size(MB)")) or 0.0, 4),
                                    "hccs_bw_gbs": round(_float_or_none((binfo.get("HCCS") or {}).get("Bandwidth(GB/s)")) or 0.0, 4),
                                    "rdma_mb": round(_float_or_none((binfo.get("RDMA") or {}).get("Transit Size(MB)")) or 0.0, 4)})
        top_ops.sort(key=lambda x: -x["elapse_ms"])
        op_types = []
        for b in sorted(by_op_type.values(), key=lambda x: -x["elapse_ms"]):
            row = {k: (round(v, 4) if isinstance(v, float) else v) for k, v in b.items()}
            if b["hccs_transit_ms"] > 0:
                row["hccs_avg_bw_gbs"] = round(b["hccs_size_mb"] / b["hccs_transit_ms"], 4)
            if b["rdma_transit_ms"] > 0:
                row["rdma_avg_bw_gbs"] = round(b["rdma_size_mb"] / b["rdma_transit_ms"], 4)
            op_types.append(row)
        return ("communication", {
            "source_id": source["source_id"], "relative_locator": source["relative_locator"],
            "rank_key": source["rank_key"], "capture_id": source["capture_id"], "steps": steps,
            "total_ops": sum(b["count"] for b in by_op_type.values()),
            "total_elapse_ms": round(total_elapse, 4), "total_transit_ms": round(total_transit, 4),
            "total_wait_ms": round(total_wait, 4), "total_sync_ms": round(total_sync, 4),
            "total_idle_ms": round(total_idle, 4), "by_op_type": op_types, "top_ops": top_ops[:10],
        })
    if stem == "communication_matrix":
        transports = {}
        for step_name, groups in data.items():
            if not isinstance(groups, dict):
                continue
            for gtype in ("collective", "p2p"):
                ops = groups.get(gtype)
                if not isinstance(ops, dict):
                    continue
                for op_name, pairs in ops.items():
                    if not isinstance(pairs, dict):
                        continue
                    for pair, detail in pairs.items():
                        if not isinstance(detail, dict):
                            continue
                        tt = str(detail.get("Transport Type", "UNKNOWN"))
                        sz = _float_or_none(detail.get("Transit Size(MB)")) or 0.0
                        tm = _float_or_none(detail.get("Transit Time(ms)")) or 0.0
                        bw = _float_or_none(detail.get("Bandwidth(GB/s)"))
                        bucket = transports.setdefault(tt, {"transport": tt, "links": 0, "total_size_mb": 0.0,
                                                            "total_time_ms": 0.0, "min_bw_gbs": None, "max_bw_gbs": None})
                        bucket["links"] += 1; bucket["total_size_mb"] += sz; bucket["total_time_ms"] += tm
                        if bw is not None and sz > 0:
                            bucket["min_bw_gbs"] = bw if bucket["min_bw_gbs"] is None else min(bucket["min_bw_gbs"], bw)
                            bucket["max_bw_gbs"] = bw if bucket["max_bw_gbs"] is None else max(bucket["max_bw_gbs"], bw)
        summary_rows = []
        for b in sorted(transports.values(), key=lambda x: -x["total_size_mb"]):
            row = {k: (round(v, 4) if isinstance(v, float) else v) for k, v in b.items()}
            if b["total_time_ms"] > 0:
                row["weighted_bw_gbs"] = round(b["total_size_mb"] / b["total_time_ms"], 4)
            summary_rows.append(row)
        return ("communication_matrix", {
            "source_id": source["source_id"], "relative_locator": source["relative_locator"],
            "rank_key": source["rank_key"], "capture_id": source["capture_id"], "transports": summary_rows,
        })
    return None


def _ancillary_csv(source, budget):
    """Parse small Ascend summary CSVs (step_trace_time, api_statistic, hccl_statistic)."""
    stem = Path(source["path"]).stem.lower()
    if stem.startswith("step_trace_time"):
        kind = "step_trace_time"
    elif stem.startswith("api_statistic"):
        kind = "api_statistic"
    elif stem.startswith("hccl_statistic"):
        kind = "hccl_statistic"
    else:
        return None
    rows = []
    with open(_check_path(source["path"]), "r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames or len(reader.fieldnames) > 128:
            return None
        for idx, raw in enumerate(reader, 2):
            budget.use()
            if None in raw:
                break
            rows.append({k.strip(): (v.strip() if isinstance(v, str) else v) for k, v in raw.items()})
            if len(rows) >= 200:
                break
    return (kind, {"source_id": source["source_id"], "relative_locator": source["relative_locator"],
                   "rank_key": source["rank_key"], "capture_id": source["capture_id"], "rows": rows})


def _csv(source, budget):
    basename = Path(source["path"]).stem.lower()
    if basename.startswith(("step_trace_time", "api_statistic", "hccl_statistic")):
        return [], [], []
    family = next((family for family in ("kernel_details", "op_summary", "op_statistic", "step_trace") if basename.startswith(family)), None)
    if family is None:
        return [], [], ["Unrecognized CSV inventoried only"]
    events, aggregate, notes = [], [], []
    # csv.field_size_limit is process-global: never mutate it in this library.
    with open(_check_path(source["path"]), "r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        fields = reader.fieldnames
        if not fields or len(fields) > 256 or len({_norm(f) for f in fields}) != len(fields):
            raise EngineError("unsupported_schema", "Missing, excessive, or ambiguous CSV columns")
        if any(len(field.encode("utf-8")) > budget.limits["max_field_bytes"] for field in fields):
            raise EngineError("limit_exceeded", "CSV field limit exceeded")
        start_field = next((field for field in fields if _norm(field) in ("startns", "startus", "startms", "starttimens", "starttimeus", "starttimems", "taskstarttimens", "taskstarttimeus", "taskstarttimems", "starttime", "start")), None)
        duration_field = next((field for field in fields if _norm(field) in ("durationns", "durationus", "durationms", "duration", "taskdurationns", "taskdurationus", "taskdurationms", "elapsedtimens", "elapsedtimeus")), None)
        end_field = next((field for field in fields if _norm(field) in ("endns", "endus", "endms", "endtimens", "endtimeus", "endtimems", "endtime", "end")), None)
        if family == "step_trace":
            start_field = start_field or next((field for field in fields if _norm(field) in ("fpstartns", "fpstartus", "fpstartms")), None)
            end_field = end_field or next((field for field in fields if _norm(field) in ("iterationendns", "iterationendus", "iterationendms")), None)
            duration_field = duration_field or next((field for field in fields if _norm(field) in ("iterationtimens", "iterationtimeus", "iterationtimems")), None)
        if family == "op_statistic":
            start_field = None
        for index, raw in enumerate(reader, 2):
            budget.use()
            if None in raw or any(value is None for value in raw.values()):
                raise EngineError("unsupported_schema", "CSV row does not match header")
            if any(len(value.encode("utf-8")) > budget.limits["max_field_bytes"] for value in raw.values()):
                raise EngineError("limit_exceeded", "CSV field limit exceeded")
            row = {_norm(key): value for key, value in raw.items()}
            row_unit = str(_pick(row, "time_unit", "timestamp_unit", default="")).lower()
            start_unit = (_unit(start_field) if start_field else None) or (row_unit if row_unit in _UNITS else None)
            finish_field = end_field or duration_field
            finish_unit = (_unit(finish_field) if finish_field else None) or (row_unit if row_unit in _UNITS else None)
            if start_field and finish_field and start_unit and finish_unit:
                start = _ns(raw[start_field], start_unit)
                finish = _ns(raw[finish_field], finish_unit)
                end = finish if end_field else start + finish
                event = _event(source, row, index, start, end)
                if family == "step_trace":
                    event["activity"] = "logical_op"
                    event["kind"] = "unknown"
                events.append(event)
            else:
                # Aggregate source is a hotspot only; never invent calls or percentiles.
                name = str(_pick(row, "name", "op_name", "op_type", "kernel_name", default="unknown"))
                total_field = next((field for field in fields if _norm(field).startswith(("totaltime", "totalduration", "taskduration", "duration")) and _unit(field)), None)
                total_ns = _ns(raw[total_field], _unit(total_field)) if total_field and raw[total_field] else None
                if total_ns is not None and total_ns < 0:
                    raise EngineError("invalid_time", "Negative aggregate duration")
                count_value = _pick(row, "count", "calls", "occurrences", default=None)
                count = _integer(count_value, "count") if count_value is not None else None
                if count is not None and count < 0:
                    raise EngineError("unsupported_schema", "Negative aggregate count")
                node, rank = _row_identity(source, row)
                aggregate.append({"source_id": source["source_id"], "locator": f"{source['relative_locator']}#row={index}",
                                  "rank_key": f"{node}:{rank}", "name": name,
                                  "kind": _kind(_pick(row, "kind", "op_type", "task_type"), name),
                                  "duration_ns": total_ns, "count": count,
                                  "distribution": None, "timeline_available": False})
        if aggregate:
            notes.append("Aggregate/no explicit timing-unit evidence: hotspots only; no timeline or call distribution")
    return events, aggregate, notes


def collect(input_roots: list[str], limits: dict | None = None) -> dict:
    """Inventory and parse existing evidence without modifying input files.

    A rank's single DB wins over companion CSVs in the same capture. Multiple
    DBs for a capture/rank fail closed. All CSV companions remain in sources.
    """
    if not isinstance(input_roots, list) or not input_roots or any(not isinstance(p, str) or not p for p in input_roots):
        raise EngineError("invalid_input", "input_roots must be a nonempty list of paths")
    bounds = _limits(limits)
    try:
        sources = _scan(input_roots, bounds)
        budget = _Budget(bounds)
        events, aggregate, notes = [], [], []
        ancillary = {}
        ancillary_seen = set()
        # Parse even shadowed recognized CSVs, boundedly, to validate and inventory
        # their own rank evidence before deciding whether they may contribute.
        csv_candidates = []
        trace_candidates = []
        from .advisor_roofline import parse_advisor_xlsx
        from .comm_detail import parse_cluster_analysis_db, parse_cluster_output, parse_group_mapping, parse_sqlite_hccl
        from .memory import inspect_safetensors_header, parse_memory_csv, parse_model_config_memory, parse_sqlite_memory
        # Prefer ASCEND_PROFILER_OUTPUT over PROF_*/analyze or mindstudio_profiler_output for ancillary files.
        ordered_sources = sorted(sources, key=lambda s: ("ascend_profiler_output" not in s["relative_locator"].lower(), s["path"]))
        for source in ordered_sources:
            fmt = source["format"]
            if fmt == "sqlite":
                cluster_items = parse_cluster_analysis_db(source, max_rows=bounds["max_rows"])
                if cluster_items:
                    for ckind, cval in cluster_items:
                        akey = (ckind, source["capture_id"], source["relative_locator"])
                        if akey not in ancillary_seen:
                            ancillary_seen.add(akey)
                            ancillary.setdefault(ckind, []).append(cval)
                    source["usage"] = "ancillary_summary"
                    continue
                mem_items = parse_sqlite_memory(source, max_rows=bounds["max_rows"])
                for mkind, mval in mem_items:
                    akey = (mkind, source["capture_id"], source["rank_key"])
                    if akey not in ancillary_seen:
                        ancillary_seen.add(akey)
                        ancillary.setdefault(mkind, []).append(mval)
                try:
                    parsed, aggregated, limitations = _database(source, budget)
                except EngineError as exc:
                    if exc.code == "unsupported_schema" and any(k == "msmemscope" for k, _ in mem_items):
                        source["usage"] = "ancillary_summary"
                        continue
                    raise
                hccl_db = parse_sqlite_hccl(source, max_rows=bounds["max_rows"])
                if hccl_db is not None:
                    akey = ("sqlite_hccl", source["capture_id"], source["rank_key"])
                    if akey not in ancillary_seen:
                        ancillary_seen.add(akey)
                        ancillary.setdefault("sqlite_hccl", []).append(hccl_db)
            elif fmt == "csv":
                anc = _ancillary_csv(source, budget) or parse_memory_csv(source, max_rows=bounds["max_rows"]) or parse_cluster_output(source, max_rows=bounds["max_rows"])
                if anc is not None:
                    akind, aval = anc
                    akey = (akind, source["capture_id"], source["rank_key"])
                    if akey not in ancillary_seen:
                        ancillary_seen.add(akey)
                        ancillary.setdefault(akind, []).append(aval)
                        source["usage"] = "ancillary_summary"
                    else:
                        source["usage"] = "supplemental_not_counted"
                    continue
                parsed, aggregated, limitations = _csv(source, budget)
            elif fmt == "json":
                anc = _ancillary_json(source)
                if anc is None and Path(source["path"]).stem.lower() == "profiler_metadata":
                    gm = parse_group_mapping(source)
                    if gm is not None:
                        anc = ("group_mapping", gm)
                if anc is None and Path(source["path"]).stem.lower() == "config" and source["size_bytes"] <= 16 * 1024 * 1024:
                    try:
                        cfg_data = json.loads(_check_path(source["path"]).read_text(encoding="utf-8-sig"))
                    except (OSError, UnicodeError, ValueError):
                        cfg_data = None
                    if isinstance(cfg_data, dict):
                        m_est = parse_model_config_memory(source, cfg_data)
                        if m_est is not None:
                            anc = ("model_config_mem_est", m_est)
                if anc is None:
                    anc = parse_cluster_output(source, max_rows=bounds["max_rows"])
                if anc is not None:
                    akind, aval = anc
                    akey = (akind, source["capture_id"], source["rank_key"])
                    if akey not in ancillary_seen:
                        ancillary_seen.add(akey)
                        ancillary.setdefault(akind, []).append(aval)
                        source["usage"] = "ancillary_summary"
                    else:
                        source["usage"] = "supplemental_not_counted"
                    continue
                source["usage"] = "inventory_only"
                if "trace" in Path(source["path"]).stem.lower():
                    trace_candidates.append(source)
                notes.append("JSON/Chrome trace inventoried only; not deeply parsed")
                continue
            elif fmt == "safetensors":
                st_info = inspect_safetensors_header(source)
                if st_info is not None:
                    akey = ("safetensors_weights", source["capture_id"], source["relative_locator"])
                    if akey not in ancillary_seen:
                        ancillary_seen.add(akey)
                        ancillary.setdefault("safetensors_weights", []).append(st_info)
                        source["usage"] = "ancillary_summary"
                else:
                    source["usage"] = "inventory_only"
                continue
            elif fmt == "xlsx":
                adv = parse_advisor_xlsx(source)
                if adv is not None:
                    akey = ("advisor", source["capture_id"], source["relative_locator"])
                    if akey not in ancillary_seen:
                        ancillary_seen.add(akey)
                        ancillary.setdefault("advisor", []).append(adv)
                        source["usage"] = "ancillary_summary"
                else:
                    source["usage"] = "inventory_only"
                continue
            else:
                source["usage"] = "configuration_evidence"
                notes.append("Configuration inventoried as ancillary evidence; no timing inferred")
                continue
            notes.extend(limitations)
            source["event_count"] = len(parsed)
            source["aggregate_row_count"] = len(aggregated)
            keys = {event["rank_key"] for event in parsed} | {row["rank_key"] for row in aggregated}
            keys = keys or {source["rank_key"]}
            source["rank_keys"] = sorted(keys)
            if len(keys) == 1:
                source["rank_key"] = next(iter(keys))
            if fmt == "csv":
                csv_candidates.append((source, parsed, aggregated))
            else:
                source["usage"] = "primary"
                events.extend(parsed)
                aggregate.extend(aggregated)
        actual_db_keys = {}
        for source in sources:
            if source["format"] != "sqlite" or source.get("usage") != "primary":
                continue
            for rank_key in source.get("rank_keys", [source["rank_key"]]):
                key = source["capture_id"], rank_key
                if any(capture == key[0] and _compatible_keys(other, key[1]) for capture, other in actual_db_keys):
                    raise EngineError("ambiguous_database", "Database rank evidence is ambiguous")
                actual_db_keys[key] = source
        csv_primaries = set()
        # Prefer actual per-call timeline CSVs (kernel_details before op_summary) to aggregates.
        csv_candidates.sort(key=lambda item: (not bool(item[1]), not Path(item[0]["path"]).stem.lower().startswith("kernel_details"), item[0]["path"]))
        for source, parsed, aggregated in csv_candidates:
            relevant = {(source["capture_id"], key) for key in source.get("rank_keys", [source["rank_key"]])}
            existing = set(actual_db_keys) | csv_primaries
            if any(capture == other_capture and _compatible_keys(rank, other_rank)
                   for capture, rank in relevant for other_capture, other_rank in existing):
                source["usage"] = "supplemental_not_counted"
                notes.append("Companion CSV retained as supplemental evidence, not added to primary counts")
                continue
            csv_primaries.update(relevant)
            source["usage"] = "primary"
            events.extend(parsed)
            aggregate.extend(aggregated)
        trace_only_used = False
        existing_primaries = set(actual_db_keys) | csv_primaries
        for source in trace_candidates:
            rk_key = (source["capture_id"], source["rank_key"])
            if any(capture == rk_key[0] and _compatible_keys(rk_key[1], other_rank) for capture, other_rank in existing_primaries):
                continue
            parsed_tr, tr_notes = _parse_trace_only_json(source, budget)
            if parsed_tr:
                trace_only_used = True
                source["usage"] = "primary"
                source["event_count"] = len(parsed_tr)
                source["rank_keys"] = [source["rank_key"]]
                existing_primaries.add(rk_key)
                events.extend(parsed_tr)
                notes = [n for n in notes if n != "JSON/Chrome trace inventoried only; not deeply parsed"]
                notes.extend(tr_notes)
        rank_keys = sorted({e["rank_key"] for e in events} | {r["rank_key"] for r in aggregate})
        comm_anc_ranks = (
            {x["rank_key"] for x in ancillary.get("communication", [])}
            | {x["rank_key"] for x in ancillary.get("hccl_statistic", [])}
            | {x["rank_key"] for x in ancillary.get("sqlite_hccl", [])}
        )
        mem_anc_ranks = (
            {x["rank_key"] for x in ancillary.get("memory_record", [])}
            | {x["rank_key"] for x in ancillary.get("operator_memory", [])}
            | {x["rank_key"] for x in ancillary.get("npu_module_mem", [])}
            | {x["rank_key"] for x in ancillary.get("msmemscope", [])}
        )
        ranks = []
        by_rank = {}
        for key in rank_keys:
            rank_events = [event for event in events if event["rank_key"] == key]
            node, rank = key.split(":", 1)
            steps = sorted({e["step"] for e in rank_events if e.get("step") not in (None, "", "unknown")})
            has_timeline = any(e["activity"] == "device" for e in rank_events)
            has_comm = has_timeline and key in comm_anc_ranks and (
                any(e.get("kind") == "communication" for e in rank_events) or any(x["rank_key"] == key for x in ancillary.get("sqlite_hccl", []))
            )
            has_pmu = any("pmu" in e and any(k.endswith("_ratio") or k == "cube_utilization" for k in e["pmu"]) for e in rank_events)
            has_mem = key in mem_anc_ranks
            ranks.append({"rank_key": key, "node_id": node, "rank_id": rank,
                          "event_count": len(rank_events), "steps": steps})
            by_rank[key] = {"device_timeline": has_timeline,
                            "communication": has_comm, "clock_alignment": False, "pmu": has_pmu, "memory": has_mem}
        all_comm = bool(by_rank) and all(r["communication"] for r in by_rank.values())
        has_any_mem = bool(mem_anc_ranks)
        capabilities = {"device_timeline": any(r["device_timeline"] for r in by_rank.values()),
                        "communication": all_comm, "clock_alignment": False,
                        "pmu": any(r["pmu"] for r in by_rank.values()),
                        "memory": has_any_mem,
                        "group_mapping": bool(ancillary.get("group_mapping")),
                        "cluster_summary": bool(
                            ancillary.get("cluster_step_trace")
                            or ancillary.get("cluster_communication")
                            or ancillary.get("cluster_comm_bandwidth")
                            or ancillary.get("communication_matrix")
                        ),
                        "advisor": bool(ancillary.get("advisor")),
                        "trace_only": trace_only_used,
                        "by_rank": by_rank, "aggregate_hotspots": bool(aggregate)}
        notes.append("No cross-rank clock alignment is established")
        if not all_comm:
            notes.append("Communication coverage is not proven; absence of communication is not zero")
        result = {"sources": sources, "events": events, "capabilities": capabilities,
                  "limitations": list(dict.fromkeys(notes)), "ranks": ranks, "aggregate_rows": aggregate}
        if ancillary:
            result["ancillary"] = ancillary
        return result
    except EngineError:
        raise
    except (OSError, UnicodeError, csv.Error, ValueError) as exc:
        raise EngineError("input_unreadable", f"Cannot read profiling input: {exc}") from None


def _trace_us_to_ns(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        text = str(value).strip()
        if len(text) > 128:
            return None
        with localcontext() as ctx:
            ctx.prec = 160
            num = Decimal(text) * Decimal(1000)
            if not num.is_finite() or abs(num) > (1 << 63) - 1:
                return None
            return int(num.to_integral_value())
    except (DecimalException, ValueError, OverflowError):
        return None


def _parse_trace_only_json(source, budget):
    """Bounded Chrome-trace fallback when a capture has no primary SQLite DB or CSV."""
    from .correlate import iter_trace_events

    path = _check_path(source["path"])
    if source["size_bytes"] > budget.limits["max_bytes"]:
        return [], ["Trace-only JSON exceeds max_bytes budget; inventoried only"]
    raw_items = []
    try:
        for ev in iter_trace_events(path, max_events=max(budget.limits["max_rows"] * 4, 200_000)):
            raw_items.append(ev)
    except EngineError as exc:
        if exc.code in ("invalid_trace", "timeout"):
            return [], []
        raise

    device_pids = set()
    host_pids = set()
    step_spans = []
    for ev in raw_items:
        ph = str(ev.get("ph") or "")
        pid = ev.get("pid")
        cat_l = str(ev.get("cat") or "").lower()
        name = str(ev.get("name") or "")
        if ph == "M" and name == "process_name":
            pname = str(((ev.get("args") or {}) if isinstance(ev.get("args"), dict) else {}).get("name") or "").lower()
            if any(k in pname for k in ("ascend hardware", "npu", "hccl", "device")):
                device_pids.add(pid)
            elif any(k in pname for k in ("python", "pytorch", "cpu", "host", "cann")):
                host_pids.add(pid)
        elif ph == "X" and cat_l in ("user_annotation", "cpu_op"):
            m = re.match(r"^profilerstep#(\d+)", name.strip(), re.I)
            if m:
                s_ns = _trace_us_to_ns(ev.get("ts"))
                d_ns = _trace_us_to_ns(ev.get("dur"))
                if s_ns is not None and d_ns is not None and d_ns >= 0:
                    step_spans.append((m.group(1), s_ns, s_ns + d_ns))

    host_cats = {"cpu_op", "user_annotation", "python_function", "enqueue", "dequeue", "cann_api", "acl_api", "runtime", "host"}
    parsed = []
    for idx, ev in enumerate(raw_items):
        if ev.get("ph") != "X":
            continue
        pid = ev.get("pid")
        cat = str(ev.get("cat") or "")
        cat_l = cat.lower()
        name = str(ev.get("name") or "unknown")
        if cat_l in host_cats or pid in host_pids or name.lower().startswith("profilerstep"):
            continue
        is_dev = (
            pid in device_pids
            or cat_l in ("kernel", "ai_core", "ai_vector_core", "ai_cpu", "hccl", "communication", "ascend_hardware", "npu", "aicore", "aiv")
            or "kernel" in cat_l
            or "hccl" in cat_l
            or "hcom_" in name.lower()
        )
        if not is_dev:
            continue
        s_ns = _trace_us_to_ns(ev.get("ts"))
        d_ns = _trace_us_to_ns(ev.get("dur"))
        if s_ns is None or d_ns is None or d_ns < 0:
            continue
        e_ns = s_ns + d_ns
        budget.use()
        args = ev.get("args") if isinstance(ev.get("args"), dict) else {}
        step_val = "unknown"
        if args.get("step") not in (None, ""):
            step_val = str(args["step"])
        elif step_spans:
            matching_steps = {st for st, sa, sb in step_spans if sa <= s_ns and e_ns <= sb}
            if len(matching_steps) == 1:
                step_val = next(iter(matching_steps))
        parsed.append({
            "rank_key": source["rank_key"],
            "node_id": source["node_id"],
            "rank_id": source["rank_id"],
            "capture_id": source["capture_id"],
            "clock_domain": f"{source['rank_key']}:chrome_trace:{source['capture_id']}",
            "start_ns": s_ns,
            "end_ns": e_ns,
            "name": name,
            "kind": _kind(cat_l, name),
            "stream_id": str(ev.get("tid") if ev.get("tid") is not None else "unknown"),
            "shape": str(args.get("Input Dims") or args.get("shape") or "unknown"),
            "dtype": str(args.get("Input type") or args.get("dtype") or "unknown"),
            "format": str(args.get("Input format") or args.get("format") or "unknown"),
            "step": step_val,
            "activity": "device",
            "locator": {"source_id": source["source_id"], "kind": "chrome_trace", "event_index": idx},
        })
    if not parsed:
        return [], []
    return parsed, ["Trace-only primary extraction from Chrome trace (us->ns); hardware PMU counters and full HCCL Wait/Transit decomposition are unavailable"]


def _valid_event(event):
    if not isinstance(event, dict):
        raise EngineError("invalid_event", "Events must be dictionaries")
    for key in ("start_ns", "end_ns"):
        if isinstance(event.get(key), bool) or not isinstance(event.get(key), int):
            raise EngineError("invalid_event", "Event timestamps must be integer nanoseconds")
    if event["end_ns"] < event["start_ns"]:
        raise EngineError("invalid_event", "Event end precedes start")
    if not isinstance(event.get("rank_key"), str):
        raise EngineError("invalid_event", "rank_key is required")


def _comm_capability(capabilities, rank_key):
    if not capabilities:
        return False
    rank = capabilities.get("by_rank", {}).get(rank_key, {})
    return rank.get("communication", capabilities.get("communication", False)) is True


def summarize(events: list[dict], windows: list[dict] | None = None, top_n=20,
              capabilities: dict | None = None) -> dict:
    """Pure rank/window accounting; full-call distributions use Type 7.

    Device-event intervals alone establish busy union. Logical operations do not.
    Communication/exposure is unknown unless coverage is explicitly asserted;
    fused or unknown-kind device activity also prevents full exposed accounting.
    With no windows each rank/source clock domain gets its own observed window.
    """
    if not isinstance(top_n, int) or isinstance(top_n, bool) or top_n < 0:
        raise EngineError("invalid_input", "top_n must be a nonnegative integer")
    for event in events:
        _valid_event(event)
    notes = ["Ranks and unaligned clock domains are accounted independently"]
    if windows is None:
        groups = {}
        for event in events:
            key = event["rank_key"], event.get("clock_domain", "unknown")
            groups.setdefault(key, []).append(event)
        windows = [{"window_id": f"observed:{index}", "rank_key": rank,
                    "clock_domain": clock, "start_ns": min(e["start_ns"] for e in group),
                    "end_ns": max(e["end_ns"] for e in group)}
                   for index, ((rank, clock), group) in enumerate(sorted(groups.items()), 1)]
    rows, hotspots = [], []
    seen_windows = set()
    for window in windows:
        if not isinstance(window, dict) or not isinstance(window.get("rank_key"), str) or "window_id" not in window:
            raise EngineError("invalid_window", "Each window needs window_id and rank_key")
        left, right = window.get("start_ns"), window.get("end_ns")
        if any(isinstance(value, bool) or not isinstance(value, int) for value in (left, right)) or right < left:
            raise EngineError("invalid_window", "Window timestamps must be ordered integer nanoseconds")
        rank = window["rank_key"]
        window_identity = rank, str(window["window_id"])
        if window_identity in seen_windows:
            raise EngineError("invalid_window", "Duplicate rank/window identity")
        seen_windows.add(window_identity)
        candidates = [event for event in events if event["rank_key"] == rank and
                      event["start_ns"] < right and event["end_ns"] > left and
                      ("clock_domain" not in window or event.get("clock_domain", "unknown") == window["clock_domain"])]
        domains = {e.get("clock_domain", "unknown") for e in candidates}
        if len(domains) > 1:
            raise EngineError("unaligned_clock", "Window crosses unaligned source clock domains")
        device, compute, comm, noncomm = [], [], [], []
        durations = []
        hotspot_groups = {}
        clipped = 0
        kinds = set()
        event_count = 0
        for event in candidates:
            a, b = max(left, event["start_ns"]), min(right, event["end_ns"])
            if a >= b:
                continue
            complete = event["start_ns"] >= left and event["end_ns"] <= right
            key = (str(event.get("name", "unknown")), str(event.get("kind", "unknown")),
                   str(event.get("shape", "unknown")), str(event.get("dtype", "unknown")),
                   str(event.get("format", "unknown")), str(event.get("activity", "device")))
            group = hotspot_groups.setdefault(key, {"rank_key": rank, "window_id": window["window_id"],
                        "name": key[0], "kind": key[1], "shape": key[2], "dtype": key[3], "format": key[4],
                        "activity": key[5], "count": 0, "duration_ns": 0, "clipped_event_count": 0,
                        "_durations": [], "_pmu_w": {}, "_pmu_wt": {}, "_pmu_meta": {}, "locators": []})
            group["count"] += 1
            dur = b - a
            group["duration_ns"] += dur
            if complete:
                group["_durations"].append(dur)
                epmu = event.get("pmu")
                if isinstance(epmu, dict):
                    for pk, pv in epmu.items():
                        if isinstance(pv, (int, float)):
                            group["_pmu_w"][pk] = group["_pmu_w"].get(pk, 0.0) + pv * dur
                            group["_pmu_wt"][pk] = group["_pmu_wt"].get(pk, 0) + dur
                        elif isinstance(pv, str) and pk not in group["_pmu_meta"]:
                            group["_pmu_meta"][pk] = pv
            else:
                group["clipped_event_count"] += 1
            if len(group["locators"]) < 16 and event.get("locator") is not None:
                group["locators"].append(event["locator"])
            if event.get("activity", "device") != "device" or event.get("kind") == "logical_op":
                continue
            event_count += 1
            device.append((a, b))
            kind = event.get("kind", "unknown")
            kinds.add(kind)
            if kind == "compute":
                compute.append((a, b))
                noncomm.append((a, b))
            elif kind == "communication":
                comm.append((a, b))
            if complete:
                durations.append(b - a)
            else:
                clipped += 1
        available = bool(device)
        busy = union_length(device) if available else None
        span = max(b for _, b in device) - min(a for a, _ in device) if available else None
        communication_known = _comm_capability(capabilities, rank)
        compute_ns = union_length(compute) if available else None
        comm_ns = union_length(comm) if available and (comm or communication_known) else None
        overlap = compute_ns + union_length(comm) - union_length(compute + comm) if available and comm_ns is not None else None
        exposed = subtract_length(comm, noncomm) if available and communication_known and not (kinds - {"compute", "communication"}) else None
        if not communication_known:
            notes.append("Communication coverage unknown; missing communication is not zero")
        if "fused" in kinds:
            notes.append("Fused activity counted once in busy; complete exposed communication is unavailable")
        if not available:
            notes.append("No device timeline in a window; device metrics unavailable, not zero")
        row = {"rank_key": rank, "window_id": window["window_id"], "available": available,
               "start_ns": left, "end_ns": right, "clock_domain": next(iter(domains), window.get("clock_domain", "unknown")),
               "window_duration_ns": right - left, "observed_span_ns": span,
               "device_busy_union_ns": busy, "device_activity_sum_ns": sum(b - a for a, b in device) if available else None,
               "uncovered_observed_ns": span - busy if available else None,
               "uncovered_window_ns": right - left - busy if available else None,
               "compute_union_ns": compute_ns, "comm_union_ns": comm_ns,
               "compute_comm_overlap_ns": overlap, "exposed_comm_ns": exposed,
               "event_count": event_count, "clipped_event_count": clipped,
               "complete_event_count": len(durations), "distribution": distribution(durations)}
        rows.append(row)
        groups = sorted(hotspot_groups.values(), key=lambda group: (-group["duration_ns"], group["name"]))
        for group in groups[:top_n]:
            group["distribution"] = distribution(group.pop("_durations"))
            pw, pwt, pmeta = group.pop("_pmu_w"), group.pop("_pmu_wt"), group.pop("_pmu_meta")
            if pw or pmeta:
                pmu_avg = {**pmeta}
                for pk, total_w in pw.items():
                    wt = pwt.get(pk, 0)
                    if wt > 0:
                        pmu_avg[pk] = round(total_w / wt, 4)
                group["pmu_avg"] = pmu_avg
            hotspots.append(group)
    return {"rows": rows, "hotspots": hotspots, "limitations": list(dict.fromkeys(notes))}
