"""Offline CLI and single-writer analysis/evidence coordinator.

Original code: Apache-2.0. Upstream materials keep their individual licenses.
"""
from __future__ import annotations
import argparse
from contextlib import contextmanager
from decimal import Decimal
import hashlib
import html
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from . import __version__

ROOT = Path(__file__).resolve().parent.parent
TOPICS = ("overview", "compute", "communication", "schedule", "memory")
COMPREHENSIVE_TOPICS = ("overview", "compute", "communication", "schedule")
STATUSES = {"completed", "limited", "insufficient_data", "unsupported", "not_applicable", "failed", "not_requested"}
DEFAULT_BUDGETS = {"max_files": 10000, "max_depth": 8, "max_rows": 1000000, "max_total_rows": 4000000, "timeout_s": 300}
DEFAULT_HASH_BUDGET = 256 * 1024 * 1024


class Error(Exception):
    def __init__(self, code, message, exit_code=1):
        super().__init__(message); self.code = code; self.exit_code = exit_code


def load(path):
    p = Path(path)
    if p.stat().st_size > 64 * 1024 * 1024:
        raise Error("INPUT_LIMIT", "JSON control/evidence file exceeds 64 MiB")
    return json.loads(p.read_text(encoding="utf-8-sig"))


def wire(value, key=""):
    if isinstance(value, dict): return {str(k): wire(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)): return [wire(v, key) for v in value]
    if isinstance(value, Decimal): return str(value)
    if isinstance(value, int) and not isinstance(value, bool) and (key.endswith("_ns") or abs(value) > 2**53-1): return str(value)
    return value


def digest(value):
    return hashlib.sha256(json.dumps(wire(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def save(path, value):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(wire(value), f, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
            f.write("\n"); f.flush(); os.fsync(f.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary): os.unlink(temporary)


@contextmanager
def locked(run):
    lock = run / ".lock"
    try: fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError: raise Error("OUTPUT_CONFLICT", "run already has a writer; do not remove an unverified lock")
    try:
        os.write(fd, str(os.getpid()).encode()); os.close(fd)
        yield
    finally: lock.unlink(missing_ok=True)


def clean_text(value):
    text = str(value).replace("\r", " ").replace("\n", " ")
    text = re.sub(r"[\x00-\x1f\x7f]", "", text)
    text = html.escape(text)
    return re.sub(r"([\\`*\[\]{}!|])", r"\\\1", text)


def request(value):
    if not isinstance(value, dict): raise Error("INVALID_REQUEST", "request must be an object", 2)
    roots = value.get("input_roots")
    if not isinstance(roots, list) or not roots or not all(isinstance(x, str) for x in roots):
        raise Error("INVALID_REQUEST", "input_roots must be a nonempty path list", 2)
    if not isinstance(value.get("output_root"), str): raise Error("INVALID_REQUEST", "output_root is required", 2)
    def checked_path(raw, required=False):
        if str(raw).startswith(("\\\\", "//")):
            raise Error("PATH_ESCAPE", "network paths are not supported", 2)
        original = Path(raw).expanduser().absolute()
        for component in (original, *original.parents):
            if component.is_symlink() or (component.exists() and getattr(component.lstat(), "st_file_attributes", 0) & 0x400):
                raise Error("PATH_ESCAPE", "symlink/reparse input/output paths are not supported", 2)
        return original.resolve(strict=required)
    roots = [checked_path(x, True) for x in roots]
    out = checked_path(value["output_root"])
    expected = value.get("expected_ranks")
    if expected is not None and (not isinstance(expected, list) or not all(isinstance(x, str) for x in expected)):
        raise Error("INVALID_REQUEST", "expected_ranks must be a list of node:rank identifiers", 2)
    for p in roots:
        if p == out or out.is_relative_to(p) or p.is_relative_to(out):
            raise Error("PATH_ESCAPE", "input and output trees must be separate", 2)
    goal = value.get("goal", "overview")
    if goal not in (*TOPICS, "validate", "comprehensive"): raise Error("INVALID_REQUEST", "unknown goal", 2)
    topics = value.get("topics", list(COMPREHENSIVE_TOPICS) if goal == "comprehensive" else ([] if goal == "validate" else [goal]))
    if not isinstance(topics, list) or any(x not in TOPICS for x in topics) or len(topics) != len(set(topics)):
        raise Error("INVALID_REQUEST", "topics must be unique supported names", 2)
    selection = value.get("window_selection", {})
    if not isinstance(selection, dict): raise Error("INVALID_WINDOW", "window_selection must be an object", 2)
    kind = selection.get("kind")
    if kind not in (None, "full_range", "time_range", "steps"): raise Error("INVALID_WINDOW", "unknown selection", 2)
    if kind == "full_range" and selection.get("confirmation") != "explicit": raise Error("NEEDS_WINDOW", "full_range requires explicit confirmation", 3)
    if kind == "time_range":
        def strict_ns(raw_val):
            if type(raw_val) is int:
                val = raw_val
            elif isinstance(raw_val, str) and re.fullmatch(r"[+-]?\d+", raw_val):
                val = int(raw_val)
            else:
                raise Error("INVALID_WINDOW", "exact integer or decimal-string ns start/end required", 2)
            if not (-(1 << 63) <= val <= (1 << 63) - 1):
                raise Error("INVALID_WINDOW", "ns timestamp exceeds signed 64-bit range", 2)
            return val
        if "start_ns" not in selection or "end_ns" not in selection:
            raise Error("INVALID_WINDOW", "integer-ns start/end required", 2)
        a, b = strict_ns(selection["start_ns"]), strict_ns(selection["end_ns"])
        if b <= a: raise Error("INVALID_WINDOW", "end_ns must exceed start_ns", 2)
        selection = {"kind": kind, "start_ns": str(a), "end_ns": str(b)}
    if kind == "steps" and (not isinstance(selection.get("steps"), list) or not selection["steps"]): raise Error("INVALID_WINDOW", "nonempty steps required", 2)
    budgets = dict(DEFAULT_BUDGETS)
    if not isinstance(value.get("budgets", {}), dict): raise Error("INVALID_REQUEST", "budgets must be an object", 2)
    for k, v in value.get("budgets", {}).items():
        if k not in budgets or type(v) is not int or v < 1 or v > DEFAULT_BUDGETS[k] * 4:
            raise Error("INVALID_BUDGET", "budget keys and positive bounded integers required", 2)
        budgets[k] = v
    top_n = value.get("top_n", 20)
    if type(top_n) is not int or not 1 <= top_n <= 100: raise Error("INVALID_REQUEST", "top_n must be 1..100", 2)
    privacy = value.get("privacy", {"mode": "strict_offline"})
    if not isinstance(privacy, dict) or privacy.get("mode") not in {"strict_offline", "external_llm_authorized"}: raise Error("INVALID_PRIVACY", "explicit supported privacy mode required", 2)
    if privacy["mode"] == "external_llm_authorized" and not all(privacy.get(k) for k in ("provider", "authorization_ref", "allowed_fields")):
        raise Error("INVALID_PRIVACY", "remote mode requires provider, authorization_ref and allowed_fields", 2)
    chip = value.get("chip")
    if chip is not None and (not isinstance(chip, str) or not chip.strip()):
        raise Error("INVALID_REQUEST", "chip must be a nonempty chip preset string (e.g. 910B3)", 2)
    input_sig = value.get("input_signature")
    if input_sig is not None and (not isinstance(input_sig, str) or not input_sig.strip()):
        raise Error("INVALID_REQUEST", "input_signature must be a nonempty string", 2)
    anchor = value.get("anchor")
    if anchor is not None and (not isinstance(anchor, str) or not anchor.strip()):
        raise Error("INVALID_REQUEST", "anchor must be a nonempty string", 2)
    hash_sources = value.get("hash_sources", False)
    if not isinstance(hash_sources, bool):
        raise Error("INVALID_REQUEST", "hash_sources must be boolean", 2)
    req_out = {"schema_version": "va-profile-request/1.0", "input_roots": [str(p) for p in roots], "output_root": str(out),
               "goal": goal, "topics": topics, "window_selection": selection, "budgets": budgets, "top_n": top_n,
               "phase": value.get("phase", "unknown"), "privacy": privacy, "expected_ranks": value.get("expected_ranks")}
    if chip is not None:
        req_out["chip"] = chip.strip()
    if input_sig is not None:
        req_out["input_signature"] = input_sig.strip()
    if anchor is not None:
        req_out["anchor"] = anchor.strip()
    if hash_sources:
        req_out["hash_sources"] = True
    return req_out


def extract(run, req):
    save(run / "worker-request.json", req)
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    env["PYTHONPATH"] = str(ROOT)
    with (run / "worker.stdout.log").open("w", encoding="utf-8") as stdout, (run / "worker.stderr.log").open("w", encoding="utf-8") as stderr:
        proc = subprocess.Popen([sys.executable, "-m", "ascend_rsi.worker", str(run / "worker-request.json"), str(run / "worker-result.json")],
                                stdout=stdout, stderr=stderr, env=env, cwd=str(ROOT))
        try: code = proc.wait(timeout=req["budgets"]["timeout_s"])
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            proc.kill(); proc.wait(timeout=2)
            raise Error("QUERY_TIMEOUT", "owned extraction worker terminated", 1)
    if code:
        detail = (run / "worker.stderr.log").read_text(encoding="utf-8", errors="replace")[-8000:]
        raise Error("EXTRACTION_FAILED", detail or "extraction worker failed")
    return load(run / "worker-result.json")


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def hash_sources_in_bundle(sources: list[dict], max_hash_bytes: int = DEFAULT_HASH_BUDGET) -> tuple[str, list[str]]:
    """Compute bounded SHA-256 source hashes when --hash-sources is requested."""
    hashed_bytes = 0
    hashed_count = 0
    skipped_budget = 0
    for src in sorted(sources, key=lambda s: str(s.get("path", ""))):
        p = Path(src["path"])
        if not p.is_file():
            src["identity_strength"] = "metadata"
            continue
        sz = int(src.get("size_bytes") or p.stat().st_size)
        if hashed_bytes + sz > max_hash_bytes:
            src["identity_strength"] = "metadata"
            skipped_budget += 1
            continue
        src["sha256"] = _file_sha256(p)
        src["identity_strength"] = "sha256"
        hashed_bytes += sz
        hashed_count += 1
    if skipped_budget:
        strength = "sha256_partial" if hashed_count else "metadata"
        return strength, [f"HASH_SOURCES_BUDGET_EXCEEDED: skipped {skipped_budget} source(s) beyond {max_hash_bytes} byte hash budget (hashed {hashed_bytes} bytes)"]
    return ("sha256" if hashed_count else "metadata"), []


def observations(summary, sources, ancillary=None):
    out = []
    win_by_rank = {}
    for row in (summary or {}).get("rows", []):
        win_by_rank.setdefault(str(row.get("rank_key")), row.get("window_id"))
        scope = {k: row.get(k) for k in ("rank_key", "window_id")}
        for k, v in row.items():
            if k.endswith("_ns") or k.endswith("_count"):
                out.append({"schema_version": "va-profile-observation/1.0", "observation_id": "O-" + digest([scope, k])[:16],
                            "metric_definition_id": "va-profile/1." + k, "value": wire(v, k), "unit": "ns" if k.endswith("_ns") else "count",
                            "scope": scope, "coverage": {"completeness": "unknown"},
                            "source_refs": [{"source_id": x["source_id"], "locator": {"kind": "window_filter", **scope}} for x in sources],
                            "method": "rank-local half-open intervals; clipped calls excluded from distributions",
                            "limitations": ["MISSING_OR_AMBIGUOUS_EVIDENCE"] if v is None else []})
    mem_rec = (ancillary or {}).get("memory_reconciliation") or {}
    for rk, rec in sorted((mem_rec.get("by_rank") or {}).items()):
        scope = {"rank_key": rk, "window_id": win_by_rank.get(rk, "ancillary")}
        for mk in ("p0_p1_peak_allocated_mb", "p0_p1_peak_reserved_mb", "allocator_fragmentation_mb", "unreleased_persistent_mb"):
            val = rec.get(mk)
            if val is not None:
                out.append({
                    "schema_version": "va-profile-observation/1.0",
                    "observation_id": "O-" + digest([scope, mk])[:16],
                    "metric_definition_id": "va-profile/1." + mk,
                    "value": round(float(val), 3),
                    "unit": "MB",
                    "scope": scope,
                    "coverage": {"completeness": "unknown"},
                    "source_refs": [{"source_id": x["source_id"], "locator": {"kind": "memory_ancillary", **scope}} for x in sources[:8]],
                    "method": "non-overlapping P0-P4 offline memory accounting reference",
                    "limitations": [],
                })
    return out


def prepare(req, resume=False):
    run = Path(req["output_root"])
    if run.exists() and not resume: raise Error("OUTPUT_CONFLICT", "use a new output directory or explicit --resume")
    run.mkdir(parents=True, exist_ok=True, mode=0o700)
    with locked(run):
        if (run / "request.json").exists():
            previous = load(run / "request.json")
            checkpoint = load(run / "checkpoint.json")
            if checkpoint.get("stage") == "awaiting_window":
                if {k:v for k,v in previous.items() if k!="window_selection"} != {k:v for k,v in req.items() if k!="window_selection"}:
                    raise Error("CONTEXT_MISMATCH", "only window selection may change before freeze")
            elif previous != req: raise Error("CONTEXT_MISMATCH", "frozen run request changed")
            elif (run / "context.json").exists():
                verify_sources(load(run / "context.json")); return run
        save(run / "request.json", req)
        data = extract(run, req)
        bundle = data["bundle"]
        hash_notes = []
        source_identity = "metadata"
        if req.get("hash_sources"):
            source_identity, hash_notes = hash_sources_in_bundle(bundle["sources"])
        save(run / "inventory.json", bundle)
        save(run / "capabilities.json", bundle.get("capabilities", {}))
        if req["goal"] != "validate" and not req["window_selection"].get("kind") and bundle.get("event_count"):
            save(run / "checkpoint.json", {"stage": "awaiting_window"})
            raise Error("NEEDS_WINDOW", "select steps/time_range or explicitly confirm full_range", 3)
        all_limitations = list(dict.fromkeys([*bundle.get("limitations", []), *hash_notes, *((data.get("summary") or {}).get("limitations") or [])]))
        anc_clock = ((bundle.get("ancillary") or {}).get("clock_alignment") or {}).get("clock_alignment_scope")
        clock_rel = anc_clock if anc_clock in {"same_node_verified", "same_node_only_cross_node_unaligned"} else "unknown"
        context = {"schema_version": "va-profile-context/1.0", "sources": bundle["sources"], "ranks": bundle.get("ranks", []),
                   "capabilities": bundle.get("capabilities", {}), "window_selection": req["window_selection"], "phase": req["phase"],
                   "definitions_version": "1.0", "limitations": all_limitations, "framework": {"value": "vllm-ascend", "source": "user_scope"},
                   "versions": {"package": __version__}, "clock_relation": clock_rel, "source_identity": source_identity,
                   "summary": data.get("summary")}
        if req.get("input_signature"):
            context["input_signature"] = req["input_signature"]
        obs = observations(data.get("summary"), bundle["sources"], bundle.get("ancillary"))
        context["observations_hash"] = digest(obs)
        context["context_hash"] = digest(context)
        context["run_id"] = run.name
        verify_sources(context)
        save(run / "context.json", context)
        save(run / "observations.json", obs)
        save(run / "plan.json", {"requested_topics": req["topics"], "context_hash": context["context_hash"], "required_checks": req["topics"]})
        save(run / "checkpoint.json", {"stage": "facts_ready", "context_hash": context["context_hash"]})
    return run


def verify_sources(context):
    if context.get("context_hash") != digest({k:v for k,v in context.items() if k not in {"context_hash", "run_id"}}):
        raise Error("CONTEXT_MISMATCH", "frozen context hash does not match its contents")
    for source in context["sources"]:
        p = Path(source["path"]); st = p.stat()
        if st.st_size != source["size_bytes"] or str(st.st_mtime_ns) != str(source["mtime_ns"]):
            raise Error("SOURCE_CHANGED", "source metadata changed; create a new run")
        if source.get("sha256") and _file_sha256(p) != source["sha256"]:
            raise Error("SOURCE_CHANGED", "source content hash changed; create a new run")


def _useful_evidence(context, inv):
    summary = context.get("summary") or {}
    rows = summary.get("rows") or []
    available_rows = [r for r in rows if r.get("available") and (r.get("event_count") or 0) > 0]
    useful_aggregates = [
        r for r in (inv.get("aggregate_rows") or [])
        if r.get("duration_ns") is not None or r.get("count") is not None
    ]
    return bool(available_rows), bool(useful_aggregates)


def _find_obs(obs, rank_key, *metric_suffixes):
    for sfx in metric_suffixes:
        for ob in obs:
            if (ob.get("scope") or {}).get("rank_key") == rank_key and ob.get("metric_definition_id", "").endswith(sfx) and ob.get("value") is not None:
                return ob
    for ob in obs:
        if (ob.get("scope") or {}).get("rank_key") == rank_key and ob.get("value") is not None:
            return ob
    return None


def topic_result(run, name):
    context = load(run / "context.json"); verify_sources(context)
    inv = load(run / "inventory.json"); obs = load(run / "observations.json")
    has_timeline, has_aggregate = _useful_evidence(context, inv)
    caps = context.get("capabilities", {})
    anc = inv.get("ancillary") or {}
    reasons = []; findings = []
    if name == "overview":
        if has_timeline:
            status = "completed"
        elif has_aggregate:
            status = "limited"; reasons.append("AGGREGATE_ONLY_NO_TIMELINE")
        else:
            status = "insufficient_data"; reasons.append("NO_TIMED_OR_NUMERIC_EVIDENCE")
    elif name == "compute":
        if has_timeline or has_aggregate:
            cd_by_rank = (anc.get("compute_diagnostics") or {}).get("by_rank") or {}
            rf = anc.get("roofline") or {}
            has_pmu = bool(caps.get("pmu"))
            for rk, cd in sorted(cd_by_rank.items()):
                ob = _find_obs(obs, rk, "compute_union_ns", "device_busy_union_ns")
                if not ob:
                    continue
                if cd.get("aicpu_fallbacks"):
                    state = "supported" if has_pmu else "unverified"
                    findings.append({
                        "finding_id": f"F-AICPU-{ob['observation_id']}", "kind": "hypothesis", "claim_code": "AICPU_COMPUTE_FALLBACK",
                        "summary": f"Observed {len(cd['aicpu_fallbacks'])} AI_CPU compute fallback operator(s) (top: {cd['aicpu_fallbacks'][0]['name']}).",
                        "observation_refs": [ob["observation_id"]], "scope": ob["scope"],
                        "confidence": "high" if state == "supported" else "medium", "verification_state": state,
                        "supporting_evidence": [f"observations:{ob['observation_id']}", "ancillary:compute_diagnostics.aicpu_fallbacks"],
                        "counter_evidence": [], "next_checks": ["Replace AI_CPU operators or unsupported dtypes with AI_CORE equivalents."],
                    })
                if cd.get("mte2_bound_hints"):
                    supp = [f"observations:{ob['observation_id']}", "ancillary:compute_diagnostics.mte2_bound_hints"]
                    if rf.get("status") == "ok":
                        supp.append("ancillary:roofline")
                    findings.append({
                        "finding_id": f"F-MTE2-{ob['observation_id']}", "kind": "hypothesis", "claim_code": "MEMORY_BANDWIDTH_MTE2_BOUND",
                        "summary": f"PMU shows high MTE2 transfer ratio with low MAC ratio on {cd['mte2_bound_hints'][0]['name']}.",
                        "observation_refs": [ob["observation_id"]], "scope": ob["scope"],
                        "confidence": "high" if has_pmu else "medium", "verification_state": "supported" if has_pmu else "unverified",
                        "supporting_evidence": supp, "counter_evidence": [],
                        "next_checks": ["Inspect tiling/reuse/fusion opportunities for high-MTE2 kernels."],
                    })
                if cd.get("low_block_dim_ops") and has_pmu:
                    findings.append({
                        "finding_id": f"F-BDIM-{ob['observation_id']}", "kind": "hypothesis", "claim_code": "LOW_BLOCK_DIM_UTILIZATION",
                        "summary": f"Recorded AI_CORE kernel(s) running with block_dim < 8 (e.g. {cd['low_block_dim_ops'][0]['name']}).",
                        "observation_refs": [ob["observation_id"]], "scope": ob["scope"],
                        "confidence": "high", "verification_state": "supported",
                        "supporting_evidence": [f"observations:{ob['observation_id']}", "ancillary:compute_diagnostics.low_block_dim_ops"],
                        "counter_evidence": [], "next_checks": ["Check small tensor shapes or parallel launch grid sizing."],
                    })
                if cd.get("dynamic_shape_candidates"):
                    findings.append({
                        "finding_id": f"F-DYN-{ob['observation_id']}", "kind": "hypothesis", "claim_code": "DYNAMIC_SHAPE_FRAGMENTATION",
                        "summary": f"Operator {cd['dynamic_shape_candidates'][0]['name']} ran across {cd['dynamic_shape_candidates'][0]['distinct_shapes']} distinct shapes.",
                        "observation_refs": [ob["observation_id"]], "scope": ob["scope"],
                        "confidence": "medium", "verification_state": "unverified",
                        "supporting_evidence": [f"observations:{ob['observation_id']}", "ancillary:compute_diagnostics.dynamic_shape_candidates"],
                        "counter_evidence": [], "next_checks": ["Verify whether distinct shapes come from variable request batch/seq lengths."],
                    })
                if (cd.get("cast_transdata_storm") or {}).get("triggered"):
                    findings.append({
                        "finding_id": f"F-CAST-{ob['observation_id']}", "kind": "hypothesis", "claim_code": "CAST_TRANSDATA_OVERHEAD",
                        "summary": f"Detected {cd['cast_transdata_storm']['count']} Cast/TransData/Transpose kernels ({cd['cast_transdata_storm']['share_of_compute_pct']}% of compute).",
                        "observation_refs": [ob["observation_id"]], "scope": ob["scope"],
                        "confidence": "medium", "verification_state": "unverified",
                        "supporting_evidence": [f"observations:{ob['observation_id']}", "ancillary:compute_diagnostics.cast_transdata_storm"],
                        "counter_evidence": [], "next_checks": ["Check AMP dtype alignment and contiguous ND layout across layers."],
                    })
            if has_timeline and has_pmu and (any(f["verification_state"] == "supported" for f in findings) or rf.get("status") == "ok"):
                status = "completed"
            else:
                status = "limited"
                reasons.append("BOUND_REQUIRES_VERIFIED_PMU_AND_PEAK")
                if not has_timeline:
                    reasons.append("AGGREGATE_ONLY_NO_TIMELINE")
        else:
            status = "insufficient_data"; reasons.append("NO_TIMED_OR_NUMERIC_EVIDENCE"); reasons.append("BOUND_REQUIRES_VERIFIED_PMU_AND_PEAK")
    elif name == "communication":
        if not caps.get("communication") and not caps.get("cluster_summary"):
            status = "insufficient_data"; reasons.append("COMMUNICATION_COVERAGE_UNKNOWN")
        elif not has_timeline and not caps.get("cluster_summary") and not anc.get("sqlite_hccl"):
            status = "insufficient_data"; reasons.append("NO_TIMED_OR_NUMERIC_EVIDENCE")
        else:
            cra = anc.get("cross_rank_attribution") or {}
            cls = cra.get("classification")
            if cls in ("slow_rank_host_or_dispatch", "slow_rank_compute", "mixed_straggler_and_link"):
                target_rk = (cra.get("straggler_ranks") or cra.get("waiter_ranks") or [None])[0]
                ob = _find_obs(obs, target_rk, "uncovered_observed_ns", "exposed_comm_ns", "observed_span_ns") if target_rk else None
                if ob:
                    multi = len(cra.get("supporting_sources") or []) >= 2
                    findings.append({
                        "finding_id": f"F-STRAG-{ob['observation_id']}", "kind": "hypothesis",
                        "claim_code": "COMPUTE_STRAGGLER_CAUSING_WAIT" if cls == "slow_rank_compute" else "SLOW_RANK_WAIT_PROPAGATION",
                        "summary": f"Cross-rank orthogonal attribution={cls}; stragglers={cra.get('straggler_ranks')}, waiters={cra.get('waiter_ranks')}.",
                        "observation_refs": [ob["observation_id"]], "scope": ob["scope"],
                        "confidence": "high" if multi else "medium",
                        "verification_state": "supported" if multi else "unverified",
                        "supporting_evidence": [f"observations:{ob['observation_id']}", *(f"ancillary:{s}" for s in (cra.get("supporting_sources") or []) if s != "summary_rows")],
                        "counter_evidence": [], "next_checks": ["Inspect straggler rank host/dispatch correlation before tuning collective transport."],
                    })
            if cls in ("slow_link_suspected", "mixed_straggler_and_link"):
                ev0 = (cra.get("slow_link_evidence") or [{}])[0]
                rk_hint = ev0.get("rank_key") or (obs[0]["scope"]["rank_key"] if obs else None)
                ob = _find_obs(obs, rk_hint, "comm_union_ns", "observed_span_ns") if rk_hint else None
                if ob:
                    multi = len(cra.get("supporting_sources") or []) >= 2
                    findings.append({
                        "finding_id": f"F-LINK-{ob['observation_id']}", "kind": "hypothesis", "claim_code": "SLOW_COMMUNICATION_LINK_SUSPECTED",
                        "summary": f"Low transfer bandwidth suspected on {ev0.get('transport', 'HCCL')} link (bw={ev0.get('bw_gbs', ev0.get('effective_bw_gbs'))} GB/s).",
                        "observation_refs": [ob["observation_id"]], "scope": ob["scope"],
                        "confidence": "high" if multi else "medium",
                        "verification_state": "supported" if multi else "unverified",
                        "supporting_evidence": [f"observations:{ob['observation_id']}", *(f"ancillary:{s}" for s in (cra.get("supporting_sources") or []) if s != "summary_rows")],
                        "counter_evidence": [], "next_checks": ["Compare packet size distribution and effective throughput across links."],
                    })
            if caps.get("communication") and any(f["verification_state"] == "supported" for f in findings):
                status = "completed"
            else:
                status = "limited"
                if caps.get("clock_alignment") == "same_node_verified":
                    reasons.append("SAME_NODE_CLOCK_ESTIMATED_NO_PTP")
                else:
                    reasons.append("CLOCK_RELATION_UNKNOWN")
                reasons.append("TRANSPORT_CAUSE_NOT_PROVEN")
    elif name == "memory":
        pinfos = anc.get("profiler_info") or []
        if caps.get("memory"):
            mem_rec = anc.get("memory_reconciliation") or {}
            by_rank_rec = mem_rec.get("by_rank") or {}
            mem_recs = anc.get("memory_record") or []
            mod_mems = anc.get("npu_module_mem") or []
            op_mems = anc.get("operator_memory") or []
            ms_mems = anc.get("msmemscope") or []
            for rk, rec in sorted(by_rank_rec.items()):
                ob = _find_obs(obs, rk, "p0_p1_peak_reserved_mb", "p0_p1_peak_allocated_mb", "allocator_fragmentation_mb", "unreleased_persistent_mb", "observed_span_ns")
                if not ob:
                    continue
                has_mem_rec = any(m.get("rank_key") == rk for m in mem_recs)
                has_mod_mem = any(m.get("rank_key") == rk for m in mod_mems)
                has_op_mem = any(m.get("rank_key") == rk for m in op_mems)
                has_ms = any(m.get("rank_key") == rk for m in ms_mems)
                if (rec.get("oom_event_count") or 0) > 0 or (rec.get("curve_trend") == "rising_step" and (rec.get("unreleased_persistent_mb") or 0.0) > 0):
                    supp = [f"observations:{ob['observation_id']}"]
                    if has_ms and has_op_mem:
                        supp.extend([f"msmemscope:{rk}", f"operator_memory:{rk}"])
                    elif has_ms and has_mem_rec:
                        supp.extend([f"msmemscope:{rk}", f"memory_record:{rk}"])
                    multi = len({s.split(":", 1)[0] for s in supp}) >= 2
                    findings.append({
                        "finding_id": f"F-MEM-LEAK-{ob['observation_id']}", "kind": "hypothesis",
                        "claim_code": "MEMORY_OOM_OR_LEAK_CANDIDATE",
                        "summary": f"Observed {rec.get('oom_event_count', 0)} OOM event(s) / trend={rec.get('curve_trend')} with {rec.get('unreleased_persistent_mb')} MB unreleased.",
                        "observation_refs": [ob["observation_id"]], "scope": ob["scope"],
                        "confidence": "high" if multi else "medium",
                        "verification_state": "supported" if multi else "unverified",
                        "supporting_evidence": supp, "counter_evidence": [],
                        "next_checks": ["Inspect top unreleased allocators and compare baseline vs candidate steady-state steps."],
                    })
                frag_pct = rec.get("allocator_fragmentation_pct")
                frag_mb = rec.get("allocator_fragmentation_mb")
                if frag_pct is not None and frag_mb is not None and frag_pct >= 25.0 and frag_mb >= 256.0:
                    supp = [f"observations:{ob['observation_id']}"]
                    if has_mem_rec and has_mod_mem:
                        supp.extend([f"memory_record:{rk}", f"npu_module_mem:{rk}"])
                    elif has_mem_rec and has_ms:
                        supp.extend([f"memory_record:{rk}", f"msmemscope:{rk}"])
                    multi = len({s.split(":", 1)[0] for s in supp}) >= 2
                    findings.append({
                        "finding_id": f"F-MEM-FRAG-{ob['observation_id']}", "kind": "hypothesis",
                        "claim_code": "MEMORY_ALLOCATOR_FRAGMENTATION",
                        "summary": f"Allocator reserved-vs-allocated fragmentation reached {frag_mb:.1f} MB ({frag_pct:.1f}%).",
                        "observation_refs": [ob["observation_id"]], "scope": ob["scope"],
                        "confidence": "high" if multi else "medium",
                        "verification_state": "supported" if multi else "unverified",
                        "supporting_evidence": supp, "counter_evidence": [],
                        "next_checks": ["Distinguish allocator caching headroom from fragmentation using expandable segments or tensor lifetime trace."],
                    })
                unrel = rec.get("unreleased_persistent_mb")
                if unrel is not None and unrel >= 16.0 and not ((rec.get("oom_event_count") or 0) > 0 or rec.get("curve_trend") == "rising_step"):
                    supp = [f"observations:{ob['observation_id']}"]
                    if has_op_mem and has_mem_rec:
                        supp.extend([f"operator_memory:{rk}", f"memory_record:{rk}"])
                    elif has_ms and has_op_mem:
                        supp.extend([f"msmemscope:{rk}", f"operator_memory:{rk}"])
                    multi = len({s.split(":", 1)[0] for s in supp}) >= 2
                    findings.append({
                        "finding_id": f"F-MEM-PERSIST-{ob['observation_id']}", "kind": "hypothesis",
                        "claim_code": "PERSISTENT_UNRELEASED_ALLOCATIONS",
                        "summary": f"Recorded {unrel:.2f} MB persistent unreleased allocations ({rec.get('unreleased_source')}).",
                        "observation_refs": [ob["observation_id"]], "scope": ob["scope"],
                        "confidence": "high" if multi else "medium",
                        "verification_state": "supported" if multi else "unverified",
                        "supporting_evidence": supp,
                        "counter_evidence": ["Steady-state model weights and pre-allocated KV cache pools normally remain unreleased within one window."],
                        "next_checks": ["Verify whether persistent allocations match expected weights/KV pool size or grow across steps."],
                    })
                res_mb = rec.get("residual_mb")
                if res_mb is not None and abs(float(res_mb)) >= 64.0:
                    findings.append({
                        "finding_id": f"F-MEM-RES-{ob['observation_id']}", "kind": "hypothesis",
                        "claim_code": "MEMORY_RECONCILIATION_RESIDUAL",
                        "summary": f"Non-overlapping P0-P4 memory ledger shows residual={res_mb:.1f} MB.",
                        "observation_refs": [ob["observation_id"]], "scope": ob["scope"],
                        "confidence": "low", "verification_state": "unverified",
                        "supporting_evidence": [f"observations:{ob['observation_id']}"], "counter_evidence": [],
                        "next_checks": ["Check unrecorded runtime buffers or overlapping module reserved snapshots."],
                    })
            status = "completed"
        elif pinfos and all(p.get("profile_memory") is False for p in pinfos):
            status = "not_applicable"; reasons.append("PROFILE_MEMORY_DISABLED")
        else:
            status = "insufficient_data"; reasons.append("MEMORY_ARTIFACTS_ABSENT")
    elif name == "schedule":
        if has_timeline:
            corr_by_rank: dict[str, dict] = {}
            corr_dir = run / "correlations"
            if corr_dir.is_dir():
                for cf in sorted(corr_dir.glob("*.json")):
                    cdata = load(cf)
                    if cdata.get("rank_key"):
                        corr_by_rank[str(cdata["rank_key"])] = cdata
            dag_by_rank: dict[str, dict] = {}
            dag_dir = run / "dags"
            if dag_dir.is_dir():
                for df in sorted(dag_dir.glob("*.json")):
                    ddata = load(df)
                    if ddata.get("rank_key"):
                        dag_by_rank[str(ddata["rank_key"])] = ddata
            bd_by_rank = (anc.get("breakdown") or {}).get("by_rank") or {}
            has_supported = False
            for ob in obs:
                if ob["metric_definition_id"].endswith("uncovered_observed_ns") and ob["value"] is not None and int(ob["value"]) > 0:
                    rk = str((ob.get("scope") or {}).get("rank_key"))
                    cdata = corr_by_rank.get(rk)
                    gaps = (cdata or {}).get("device_gaps") or []
                    hs = (cdata or {}).get("host_summary") or {}
                    top_cov = (gaps[0].get("host_covered_ms") or 0.0) if gaps else 0.0
                    top_unc = (gaps[0].get("device_uncovered_ms") or 0.0) if gaps else 0.0
                    if cdata and ((top_unc > 0 and top_cov / top_unc >= 0.5) or (hs.get("dispatch_gap_ms_p90") or 0.0) >= 1.0):
                        has_supported = True
                        findings.append({
                            "finding_id": "F-"+ob["observation_id"], "kind": "hypothesis", "claim_code": "HOST_DISPATCH_OR_PYTHON_GAP_SUPPORTED",
                            "summary": f"Correlated host trace accounts for {top_cov} ms of {top_unc} ms top device gap (backend={cdata.get('backend')}).",
                            "observation_refs": [ob["observation_id"]], "scope": ob["scope"], "confidence": "high",
                            "verification_state": "supported",
                            "supporting_evidence": [f"observations:{ob['observation_id']}", f"correlations:{cdata.get('backend')}"],
                            "counter_evidence": [], "next_checks": ["Inspect top_host_contributors / call_stack inside the correlated gap."],
                        })
                    else:
                        findings.append({
                            "finding_id": "F-"+ob["observation_id"], "kind": "hypothesis", "claim_code": "DEVICE_GAP_NOT_YET_HOST_BOUND",
                            "summary": "Observed gap requires all-stream coverage and a unique host-launch chain before attribution.",
                            "observation_refs": [ob["observation_id"]], "scope": ob["scope"], "confidence": "low",
                            "verification_state": "unverified", "counter_evidence": [], "next_checks": ["Inspect existing host/launch and communication evidence; do not recollect automatically."],
                        })
            for rk, ddata in sorted(dag_by_rank.items()):
                ob = _find_obs(obs, rk, "observed_span_ns", "device_busy_union_ns", "uncovered_observed_ns")
                if not ob:
                    continue
                cp = ddata.get("critical_path") or {}
                delta_ms = float(cp.get("cross_stream_exec_delta_ms") or 0.0)
                x_edges = int(ddata.get("explicit_cross_stream_edges") or 0)
                cdata = corr_by_rank.get(rk)
                bd = bd_by_rank.get(rk)
                if x_edges > 0 and delta_ms >= 1.0:
                    supp = [f"observations:{ob['observation_id']}", f"dags:{ddata.get('backend', 'dag')}"]
                    if cdata:
                        supp.append(f"correlations:{cdata.get('backend')}")
                    elif bd:
                        supp.append("breakdown:semantic_blocks")
                    has_supported = True
                    findings.append({
                        "finding_id": f"F-DAG-{ob['observation_id']}", "kind": "hypothesis", "claim_code": "CROSS_STREAM_SYNC_CRITICAL_PATH",
                        "summary": f"Explicit cross-stream event edges ({x_edges}) extend DAG critical path by {delta_ms} ms.",
                        "observation_refs": [ob["observation_id"]], "scope": ob["scope"], "confidence": "high",
                        "verification_state": "supported", "supporting_evidence": supp, "counter_evidence": [],
                        "next_checks": ["Inspect cross-stream Event_Record/Event_Wait dependencies along dominant critical streams."],
                    })
                if (ddata.get("aclgraph_replay") or {}).get("replay_detected"):
                    supp = [f"observations:{ob['observation_id']}", f"dags:{ddata.get('backend', 'dag')}"]
                    multi = bool(cdata or bd)
                    if cdata:
                        supp.append(f"correlations:{cdata.get('backend')}")
                    findings.append({
                        "finding_id": f"F-ACL-{ob['observation_id']}", "kind": "hypothesis", "claim_code": "ACLGRAPH_REPLAY_DETECTED",
                        "summary": "Repeated globalTaskId executions detected across device timeline indicating ACLGraph/graph replay.",
                        "observation_refs": [ob["observation_id"]], "scope": ob["scope"],
                        "confidence": "high" if multi else "medium",
                        "verification_state": "supported" if multi else "unverified",
                        "supporting_evidence": supp, "counter_evidence": [],
                        "next_checks": ["Avoid globalTaskId Cartesian joins; use instance timestamps and stream FIFO order."],
                    })
            for rk, bd in sorted(bd_by_rank.items()):
                ss = bd.get("steady_state") or {}
                cv = ss.get("steady_cv_pct")
                if ss.get("warmup_outlier_detected") or (cv is not None and float(cv) >= 15.0):
                    ob = _find_obs(obs, rk, "observed_span_ns", "device_busy_union_ns")
                    if not ob:
                        continue
                    cdata = corr_by_rank.get(rk)
                    ddata = dag_by_rank.get(rk)
                    supp = [f"observations:{ob['observation_id']}", "breakdown:steady_state"]
                    if cdata:
                        supp.append(f"correlations:{cdata.get('backend')}")
                    elif ddata:
                        supp.append(f"dags:{ddata.get('backend', 'dag')}")
                    multi = bool(cdata or ddata)
                    if multi:
                        has_supported = True
                    findings.append({
                        "finding_id": f"F-STEP-{ob['observation_id']}", "kind": "hypothesis", "claim_code": "STEADY_STATE_STEP_JITTER",
                        "summary": f"Step breakdown shows warmup_outliers={len(ss.get('warmup_outlier_steps') or [])}, steady CV={cv}%.",
                        "observation_refs": [ob["observation_id"]], "scope": ob["scope"],
                        "confidence": "high" if multi else "medium",
                        "verification_state": "supported" if multi else "unverified",
                        "supporting_evidence": supp, "counter_evidence": [],
                        "next_checks": ["Compare warmup/outlier step against steady-state steps before attributing dispatch jitter."],
                    })
            if has_supported:
                status = "completed"
            else:
                status = "limited"
                reasons.append("HOST_LAUNCH_CHAIN_REQUIRED")
        else:
            status = "insufficient_data"; reasons.append("NO_TIMED_OR_NUMERIC_EVIDENCE"); reasons.append("HOST_LAUNCH_CHAIN_REQUIRED")
    if context.get("limitations") and status == "completed": status = "limited"
    return {"schema_version": "va-profile-topic-result/1.0", "topic": name, "context_hash": context["context_hash"], "topic_status": status,
            "checks": [{"check_id": name+".offline_evidence", "required": True, "status": status}],
            "reason_codes": reasons, "findings": findings, "observations": [o["observation_id"] for o in obs]}


def validate_topic(run, value):
    if not isinstance(value, dict) or value.get("topic") not in TOPICS or value.get("topic_status") not in STATUSES:
        raise Error("INVALID_TOPIC", "unsupported topic or status", 2)
    context = load(run / "context.json")
    if value.get("context_hash") != context["context_hash"]: raise Error("CONTEXT_MISMATCH", "topic uses another context")
    if not value.get("checks"): raise Error("INVALID_TOPIC", "nonempty checks required", 2)
    verify_sources(context)
    registered = load(run / "observations.json")
    if digest(registered) != context.get("observations_hash"):
        raise Error("ARTIFACT_CHANGED", "registered observations changed")
    obs = {o["observation_id"]:o for o in registered}
    expected_check = value["topic"] + ".offline_evidence"
    if len(value["checks"]) != 1 or value["checks"][0].get("check_id") != expected_check or value["checks"][0].get("status") not in STATUSES:
        raise Error("INVALID_TOPIC", "frozen check identifier/status cannot be omitted or replaced", 2)
    if value["topic_status"] != value["checks"][0]["status"]:
        raise Error("INVALID_TOPIC", "topic/check status mismatch", 2)
    if any(x not in obs for x in value.get("observations", [])):
        raise Error("DANGLING_EVIDENCE", "topic cannot register new numerical facts", 2)
    for finding in value.get("findings", []):
        if finding.get("kind") not in {"fact", "hypothesis", "recommendation"}: raise Error("UNSUPPORTED_CLAIM", "invalid finding kind", 2)
        state = finding.get("verification_state")
        allowed = {"fact": {"observed"}, "hypothesis": {"unverified", "supported"}, "recommendation": {"unverified"}}[finding["kind"]]
        if state not in allowed: raise Error("UNSUPPORTED_CLAIM", "no optimization/cause verification in V1", 2)
        refs = finding.get("observation_refs", [])
        if not refs or any(x not in obs for x in refs): raise Error("DANGLING_EVIDENCE", "finding must cite registered observations", 2)
        if any(obs[x]["scope"] != finding.get("scope") for x in refs): raise Error("SCOPE_MISMATCH", "finding and evidence scopes differ", 2)
        if state == "supported":
            supp = finding.get("supporting_evidence")
            distinct_kinds = {str(x).split(":", 1)[0] for x in supp} if isinstance(supp, list) else set()
            if not isinstance(supp, list) or len(supp) < 2 or len(distinct_kinds) < 2:
                raise Error("UNSUPPORTED_CLAIM", "supported hypothesis requires >=2 distinct supporting_evidence sources", 2)
        if finding["kind"] == "fact":
            if finding.get("claim_code") != "OBSERVED_METRIC":
                raise Error("UNSUPPORTED_CLAIM", "fact claims must use the registered OBSERVED_METRIC template", 2)
            finding["summary"] = "Registered measured observation; see the referenced metric, scope and source."
    return value


def render(result, context, inventory):
    lines = ["# vLLM-Ascend 离线 Profiling 分析", "", "## 结论与数据质量", "",
             f"- 执行：{result['execution_status']}；质量：{result['analysis_quality']}。",
             "- 本报告只分析已有产物；没有执行采集、NPU工作负载或优化验证。",
             "- 框架由用户分析范围声明；未知版本/跨机时钟不推定。", "", "## 范围与专题覆盖", "",
             "| 专题 | 状态 | 限制 |", "|---|---|---|"]
    for name, topic in result["topics"].items(): lines.append(f"| {name} | {topic['topic_status']} | {clean_text(', '.join(topic.get('reason_codes', [])))} |")
    lines += ["", "## 窗口事实与证据", "", "| Observation | 指标 | 值 | 范围 |", "|---|---|---|---|"]
    for ob in result["observations"]:
        lines.append(f"| {ob['observation_id']} | {clean_text(ob['metric_definition_id'])} | {clean_text(ob['value'] if ob['value'] is not None else 'unknown')} | {clean_text(ob['scope'])} |")
    hotspots = (context.get("summary") or {}).get("hotspots") or inventory.get("aggregate_rows", [])
    lines += ["", "## 算子热点", "", "以下为工作量/调用统计，不是端到端加速承诺。", "", "```json", json.dumps(wire(hotspots)[:20], ensure_ascii=False, indent=2).replace('<','\\u003c').replace('```','\\u0060\\u0060\\u0060'), "```", "", "## 诊断与建议", ""]
    for topic in result["topics"].values():
        for f in topic.get("findings", []): lines.append(f"- **{clean_text(f['claim_code'])}** ({f['verification_state']}): {clean_text(f['summary'])}；证据：{', '.join(f['observation_refs'])}")
    if result.get("correlations"):
        lines += ["", "## Host-to-Device 关联与空窗归因", ""]
        for corr in result["correlations"]:
            hs = corr.get("host_summary") or {}
            lines.append(f"### {clean_text(corr.get('rank_key'))} ({clean_text(corr.get('backend'))}, source: {clean_text(corr.get('source_path'))})")
            lines.append(f"- 窗口：{clean_text((corr.get('window') or {}).get('window_id'))}；Host 摘要：`{clean_text(json.dumps({k: v for k, v in hs.items() if k != 'top_host_ops'}, ensure_ascii=False))}`")
            for g in (corr.get("device_gaps") or [])[:5]:
                top_names = ", ".join(f"{c['category']}:{c['name']}({c['covered_in_gap_ms']}ms)" for c in (g.get("top_host_contributors") or [])[:4])
                lines.append(f"- 设备空窗 **{g['device_uncovered_ms']} ms**（Host 有记录覆盖 {g['host_covered_ms']} ms / 无记录 {g['host_uncovered_ms']} ms）：{clean_text(top_names or '空窗内无已记录Host事件')}")
    lines += ["", "## 限制与后续验证", "", "- 缺少 Host/PMU/公共时钟等证据时，不确认 CPU 根因、硬件饱和或慢链路。", "- 如需补证，只建议读取已有离线产物；不自动采集或改环境。"]
    lines.extend('- '+clean_text(x) for x in result.get('limitations', []))
    return '\n'.join(lines)+'\n'


def _fmt_ms(ns_val):
    if ns_val is None:
        return "未知"
    return f"{int(ns_val) / 1e6:.2f} ms"


def _fmt_pct(part, whole):
    if part is None or whole is None or int(whole) <= 0:
        return "—"
    return f"{int(part) * 100.0 / int(whole):.1f}%"


def _short_rank(rank_key):
    if ":" in str(rank_key):
        node, rid = str(rank_key).rsplit(":", 1)
        return f"Rank {rid}" if rid != "unknown" else str(rank_key)
    return str(rank_key)


def render_summary(result, context, inventory):
    """Render a plain-language Chinese summary sibling to report.md and result.json."""
    summary = context.get("summary") or {}
    rows = [r for r in (summary.get("rows") or []) if r.get("available")]
    hotspots = summary.get("hotspots") or []
    anc = inventory.get("ancillary") or {}
    quality = result.get("analysis_quality", "unknown")
    quality_cn = {"sufficient": "充分可用", "limited": "可用（存在边界限制）", "unusable": "数据不足/不可用"}.get(quality, quality)

    lines = ["# Profiling 大白话解读报告", "", "## 一、一句话先看结论", ""]
    stragglers = []
    waiters = []
    if not rows:
        agg = [r for r in (inventory.get("aggregate_rows") or []) if r.get("duration_ns") is not None or r.get("count") is not None]
        if result.get("topics") and all(t.get("topic_status") == "not_requested" for t in result["topics"].values()):
            lines.append(f"- 本次仅做了**离线产物盘点校验**，共发现 {len(inventory.get('sources', []))} 个文件、{len(inventory.get('ranks', []))} 个 Rank，未执行窗口耗时分析。")
        elif agg:
            lines.append(f"- 当前数据仅有**汇总热点表**（共 {len(agg)} 条），缺少逐事件起止时间线，无法计算整步耗时、通信重叠和设备空窗，仅能查看算子工作量排名。")
        else:
            lines.append("- 当前输入中未解析出可用的带明确时间单位的设备事件或有效数值统计，无法形成性能诊断结论。")
    else:
        spans = [int(r["observed_span_ns"]) for r in rows if r.get("observed_span_ns") is not None]
        computes = [int(r["compute_union_ns"]) for r in rows if r.get("compute_union_ns") is not None]
        uncovered_list = [int(r["uncovered_observed_ns"]) for r in rows if r.get("uncovered_observed_ns") is not None]
        med_uncovered = sorted(uncovered_list)[len(uncovered_list) // 2] if uncovered_list else 0
        if len(rows) >= 2:
            for r in rows:
                sp = int(r.get("observed_span_ns") or 0)
                unc = int(r.get("uncovered_observed_ns") or 0)
                exp = int(r.get("exposed_comm_ns") or 0)
                if sp > 0 and unc / sp >= 0.40 and unc > max(med_uncovered * 3, 50_000_000):
                    stragglers.append(r)
                elif sp > 0 and exp / sp >= 0.40:
                    waiters.append(r)
        if stragglers and waiters:
            s_names = "、".join(_short_rank(r["rank_key"]) for r in stragglers)
            s_max_unc = max(int(r["uncovered_observed_ns"]) for r in stragglers)
            s_max_sp = max(int(r["observed_span_ns"]) for r in stragglers)
            w_min_exp = min(int(r["exposed_comm_ns"]) for r in waiters)
            w_max_exp = max(int(r["exposed_comm_ns"]) for r in waiters)
            c_min, c_max = (min(computes), max(computes)) if computes else (0, 0)
            lines.append(
                f"- **最核心瓶颈（疑似慢卡拖累整机）**：本次共 {len(rows)} 张卡，整步耗时约 **{_fmt_ms(max(spans))}**，"
                f"但每张卡纯计算其实只花了 **{_fmt_ms(c_min)} ~ {_fmt_ms(c_max)}**。"
            )
            lines.append(
                f"- **异常卡 {clean_text(s_names)}** 的 NPU 出现高达 **{_fmt_ms(s_max_unc)}**（占整步 **{_fmt_pct(s_max_unc, s_max_sp)}**）的全流空窗（NPU 几乎发呆），"
                f"导致其余 {len(waiters)} 张卡在集合通信里被迫暴露等待 **{_fmt_ms(w_min_exp)} ~ {_fmt_ms(w_max_exp)}**。"
            )
            lines.append(
                "- **通俗理解**：就像多人约定开会——准时到的卡在会议室干等了近 2 秒，最晚到的卡进门后大家很快开完散会；"
                "所以通信耗时最短的那张卡并不是“快卡”，反而是**最晚进入通信的疑似慢卡**。"
            )
        else:
            r0 = rows[0]
            sp = int(r0.get("observed_span_ns") or 0)
            comp = int(r0.get("compute_union_ns") or 0)
            exp = r0.get("exposed_comm_ns")
            unc = int(r0.get("uncovered_observed_ns") or 0)
            if exp is not None and sp > 0 and int(exp) > comp and int(exp) / sp >= 0.35:
                lines.append(
                    f"- **主要耗时在通信暴露**：共 {len(rows)} 张卡，代表卡（{clean_text(_short_rank(r0['rank_key']))}）整步 **{_fmt_ms(sp)}**，"
                    f"其中暴露通信 **{_fmt_ms(exp)}**（{_fmt_pct(exp, sp)}），纯计算 **{_fmt_ms(comp)}**（{_fmt_pct(comp, sp)}）。"
                )
            elif sp > 0 and unc / sp >= 0.25:
                lines.append(
                    f"- **主要耗时在设备空窗**：共 {len(rows)} 张卡，代表卡（{clean_text(_short_rank(r0['rank_key']))}）整步 **{_fmt_ms(sp)}**，"
                    f"全流未覆盖空窗 **{_fmt_ms(unc)}**（{_fmt_pct(unc, sp)}），纯计算 **{_fmt_ms(comp)}**（{_fmt_pct(comp, sp)}）。"
                )
            else:
                lines.append(
                    f"- **整体以计算为主**：共 {len(rows)} 张卡，代表卡（{clean_text(_short_rank(r0['rank_key']))}）整步 **{_fmt_ms(sp)}**，"
                    f"纯计算 **{_fmt_ms(comp)}**（{_fmt_pct(comp, sp)}），全流空窗 **{_fmt_ms(unc)}**（{_fmt_pct(unc, sp)}）。"
                )

    lines.append(f"- **可信度与边界**：分析质量为 **{quality_cn}**；仅基于已有本地导出产物只读计算，未连接 NPU 或验证优化收益，根因归类在缺少逐事件 Host 链/跨卡公共时钟时均保持“待核实假设”。")

    # Same-node clock alignment & Prefill/Decode phase hint
    clock_info = anc.get("clock_alignment") or {}
    phase_hint = anc.get("phase_hint") or {}
    if clock_info.get("clock_alignment_scope") in ("same_node_verified", "same_node_only_cross_node_unaligned"):
        for nd in clock_info.get("nodes") or []:
            if nd.get("same_node_aligned") and nd.get("max_start_skew_ms") is not None:
                lines.append(
                    f"- **同机时钟起跑偏移（{clean_text(nd['node_id'])}）**：基于主机单调时钟估算（残差 {nd['wall_monotonic_residual_ms']} ms），"
                    f"**{clean_text(_short_rank(nd['earliest_rank']))}** 最早起步，**{clean_text(_short_rank(nd['latest_rank']))}** 最晚起步（滞后 **+{nd['max_start_skew_ms']} ms**）。"
                )
    if phase_hint and phase_hint.get("inferred_phase") not in (None, "unknown"):
        phase_cn = {
            "prefill_or_chunked_prefill_likely": "疑似 Prefill / Chunked Prefill 阶段",
            "prefill_likely": "疑似 Prefill 阶段",
            "decode_likely": "疑似 Decode 阶段",
            "mixed_prefill_and_decode_likely": "疑似 Prefill + Decode 混合阶段",
        }.get(phase_hint["inferred_phase"], phase_hint["inferred_phase"])
        ev_str = "、".join(phase_hint.get("evidence") or [])
        lines.append(f"- **阶段启发线索（未验证）**：{phase_cn}（依据：{clean_text(ev_str)}）。")

    if rows:
        lines += ["", "## 二、各卡耗时一眼看懂", "", "| 卡 (Rank) | 窗口 | 整步跨度 | NPU 计算 | 集合通信 | 暴露通信 | 全流空窗 (占比) | 直观判断 |", "|---|---|---:|---:|---:|---:|---:|---|"]
        straggler_keys = {r["rank_key"] for r in stragglers}
        waiter_keys = {r["rank_key"] for r in waiters}
        for r in rows:
            rk = r["rank_key"]
            sp = r.get("observed_span_ns")
            unc = r.get("uncovered_observed_ns")
            if rk in straggler_keys:
                tag = "异常大空窗（疑似拖慢整机）"
            elif rk in waiter_keys:
                tag = "主要在集合通信里等其他卡"
            elif sp and unc and int(unc) / max(int(sp), 1) >= 0.05:
                tag = "存在明显设备空隙"
            else:
                tag = "相对正常"
            lines.append(
                f"| {clean_text(_short_rank(rk))} | {clean_text(r.get('window_id'))} | {_fmt_ms(sp)} | "
                f"{_fmt_ms(r.get('compute_union_ns'))} | {_fmt_ms(r.get('comm_union_ns'))} | "
                f"{_fmt_ms(r.get('exposed_comm_ns'))} | {_fmt_ms(unc)} ({_fmt_pct(unc, sp)}) | {tag} |"
            )

    lines += ["", "## 三、为什么慢？排除了哪些常见原因？", ""]
    if rows:
        computes = [int(r["compute_union_ns"]) for r in rows if r.get("compute_union_ns") is not None]
        if len(rows) >= 2 and computes:
            diff_pct = (max(computes) - min(computes)) * 100.0 / max(max(computes), 1)
            if diff_pct < 10.0:
                lines.append(f"- **已基本排除“某张卡 NPU 计算慢”**：全部 {len(rows)} 张卡纯计算耗时非常一致（{_fmt_ms(min(computes))} ~ {_fmt_ms(max(computes))}，差异 {diff_pct:.1f}%）。")
            else:
                lines.append(f"- **各卡计算耗时存在差异**：纯计算范围 {_fmt_ms(min(computes))} ~ {_fmt_ms(max(computes))}（差异 {diff_pct:.1f}%），需排查各卡工作负载或算子分布是否均衡。")
        mats = anc.get("communication_matrix") or []
        if mats:
            hccs_bws, hccs_sizes, hccs_times = [], [], []
            for m in mats:
                for tr in m.get("transports") or []:
                    if tr.get("transport") == "HCCS":
                        if tr.get("weighted_bw_gbs") is not None: hccs_bws.append(float(tr["weighted_bw_gbs"]))
                        hccs_sizes.append(float(tr.get("total_size_mb") or 0.0))
                        hccs_times.append(float(tr.get("total_time_ms") or 0.0))
            if hccs_bws:
                lines.append(
                    f"- **互联传输带宽参考（HCCS）**：各卡 HCCS 传输总量约 {min(hccs_sizes):.1f} ~ {max(hccs_sizes):.1f} MB，"
                    f"加权带宽 **{min(hccs_bws):.2f} ~ {max(hccs_bws):.2f} GB/s**，实际纯搬运仅约 {min(hccs_times):.1f} ~ {max(hccs_times):.1f} ms。"
                    + ("各卡链路表现一致，不支持“慢链路/硬件故障”主因。" if (max(hccs_bws) - min(hccs_bws)) / max(max(hccs_bws), 0.1) < 0.25 else "不同卡链路带宽波动较大，需进一步按包长核对。")
                )
        apis = anc.get("api_statistic") or []
        if apis and stragglers and waiters:
            api_totals = {a["rank_key"]: sum(float(row.get("Time(us)") or 0.0) for row in a.get("rows") or []) / 1000.0 for a in apis}
            sk = stragglers[0]["rank_key"]; wk = waiters[0]["rank_key"]
            if sk in api_totals and wk in api_totals:
                s_api, w_api = api_totals[sk], api_totals[wk]
                if s_api <= w_api * 1.15:
                    lines.append(
                        f"- **已基本排除“CANN/ACL 下发接口本身变慢”**：{clean_text(_short_rank(sk))} 的 API 总耗时为 **{s_api:.2f} ms**，"
                        f"不高于 {clean_text(_short_rank(wk))} 的 **{w_api:.2f} ms**；"
                        "因此大空窗大概率发生在 **CANN API 之外的 Host/CPU 侧**（如 Python 逻辑、GC/锁、CPU 绑核抢占或栈采集开销放大）。"
                    )
                else:
                    lines.append(
                        f"- **下发 API 耗时明显偏高**：{clean_text(_short_rank(sk))} 的 API 总耗时（{s_api:.2f} ms）明显高于 {clean_text(_short_rank(wk))}（{w_api:.2f} ms），需排查具体高耗时 API 调用。"
                    )
        if not mats and not apis:
            lines.append("- 当前产物缺少通信矩阵或 Host API 统计，仅基于设备时间线区间完成基础归因，需补看对应离线统计确认根因。")
    else:
        lines.append("- 当前无可用设备时间线区间，暂不展开根因排除。")

    corrs = result.get("correlations") or []
    corr_by_rank = {c.get("rank_key"): c for c in corrs if c.get("rank_key")}
    system_host_bound = False
    if corrs:
        lines += ["", "## 三（续）、Host 侧下钻关联定位（correlate）", ""]
        # Cross-rank reversal check: if both an apparent straggler and a waiting peer have huge,
        # similar CPU op overhead, the real bottleneck is system-wide Host dispatch, not one broken card!
        if stragglers and waiters:
            s_corr = next((corr_by_rank[r["rank_key"]] for r in stragglers if r["rank_key"] in corr_by_rank), None)
            w_corr = next((corr_by_rank[r["rank_key"]] for r in waiters if r["rank_key"] in corr_by_rank), None)
            if s_corr and w_corr:
                s_cpu = float((s_corr.get("host_summary") or {}).get("cpu_op_total_ms") or 0.0)
                w_cpu = float((w_corr.get("host_summary") or {}).get("cpu_op_total_ms") or 0.0)
                s_h2d = float((s_corr.get("host_summary") or {}).get("host_to_device_ms_p50") or 0.0)
                w_h2d = float((w_corr.get("host_summary") or {}).get("host_to_device_ms_p50") or 0.0)
                if s_cpu > 300.0 and w_cpu > 300.0 and abs(s_cpu - w_cpu) / max(s_cpu, w_cpu) < 0.30:
                    system_host_bound = True
                    lines.append(
                        f"> **重要反转（多卡 Host 关联交叉验证）**：表面看像 {clean_text(_short_rank(s_corr['rank_key']))} 单卡故障，"
                        f"但关联 Host 侧后发现：**{clean_text(_short_rank(w_corr['rank_key']))} 的 CPU 算子总耗时（{w_cpu:.1f} ms）"
                        f"与 {clean_text(_short_rank(s_corr['rank_key']))}（{s_cpu:.1f} ms）几乎一样慢！**"
                        f"真正差异在于队列相位：{clean_text(_short_rank(w_corr['rank_key']))} 的 `HostToDevice` 中位排队延迟为 **{w_h2d:.2f} ms**（设备持续排队等通信），"
                        f"而 {clean_text(_short_rank(s_corr['rank_key']))} 仅 **{s_h2d:.3f} ms**（队列空着等 CPU 发下一个算子）。"
                        "**核心瓶颈不是单张卡坏了，而是全机 Host/Python 下发过慢（大量小 CPU 算子或 `with_stack=true` 栈采集开销）！**"
                    )
                    lines.append("")
        for corr in corrs:
            rk = _short_rank(corr.get("rank_key"))
            hs = corr.get("host_summary") or {}
            gs = corr.get("gap_summary") or {}
            backend_cn = "SQLite DB (TASK/CANN/PyTorch)" if corr.get("backend") == "sqlite" else "Chrome Trace (trace_view.json)"
            lines.append(f"### {clean_text(rk)}（来源：{backend_cn} / `{clean_text(corr.get('source_path'))}`）")
            if gs:
                pat_cn = (
                    "大量密集小空窗累积（典型 Host/CPU 下发跟不上 NPU 执行速度）"
                    if gs.get("pattern") == "many_small_gaps"
                    else "单个或少数较长停顿"
                )
                lines.append(
                    f"- **空窗形态**：共 **{gs.get('total_gap_count', 0)}** 个设备空窗，合计 **{gs.get('total_gap_ms')} ms**，"
                    f"单次中位 P50={gs.get('gap_ms_p50')} ms、最大仅 **{gs.get('gap_ms_max')} ms** → 形态判定：**{pat_cn}**。"
                )
            if corr.get("backend") == "chrome_trace" and hs.get("host_to_device_flows"):
                lines.append(
                    f"- **下发链路与 CPU 开销**：`HostToDevice` {hs['host_to_device_flows']} 条（P50={hs.get('host_to_device_ms_p50')} ms，最大={hs.get('host_to_device_ms_max')} ms）；"
                    f"`torch_to_npu` {hs.get('torch_to_npu_flows', 0)} 条（P50={hs.get('torch_to_npu_ms_p50')} ms，最大={hs.get('torch_to_npu_ms_max')} ms）；"
                    f"窗口内 PyTorch `cpu_op` 累计耗时 **{hs.get('cpu_op_total_ms')} ms**。"
                )
            elif corr.get("backend") == "sqlite" and hs.get("selected_task_count"):
                lines.append(
                    f"- **任务关联覆盖**：共 {hs['selected_task_count']} 个设备任务，匹配 {hs.get('matched_task_count', 0)} 个，"
                    f"下发间隙 P50={hs.get('dispatch_gap_ms_p50')} ms、最大={hs.get('dispatch_gap_ms_max')} ms。"
                )
            top_ops = hs.get("top_host_ops") or []
            if top_ops:
                lines += ["", "**Host 侧最耗时 CPU/下发算子（前 8 项）**：", "", "| 类型 | Host 算子 | 调用次数 | 累计耗时 | 单次最大 |", "|---|---|---:|---:|---:|"]
                for op in top_ops[:8]:
                    lines.append(f"| {clean_text(op.get('category'))} | {clean_text(op.get('name'))} | {op.get('count', 0)} | {op.get('duration_ms')} ms | {op.get('max_ms')} ms |")
            gaps = corr.get("device_gaps") or []
            if gaps:
                lines += ["", "**最大设备空窗内的活跃 Host 函数/算子（前 5 个空窗）**：", "",
                          "| Top 空窗 | NPU 空窗 | Host 有记录 | Host 空白 | 空窗内主要活跃叶子函数/算子 |", "|---|---:|---:|---:|---|"]
                for idx, g in enumerate(gaps[:5], 1):
                    top_c = g.get("top_host_contributors") or []
                    desc = "；".join(
                        f"{clean_text(c['name'])} ({c['category']}, {c['covered_in_gap_ms']} ms)"
                        for c in top_c[:3]
                    ) or "无已记录 Python/CPU 事件（疑似未插桩 C/C++ 等待、GIL/锁、GC 或 OS 抢占）"
                    lines.append(
                        f"| #{idx} | {g['device_uncovered_ms']} ms | {g['host_covered_ms']} ms | "
                        f"{g['host_uncovered_ms']} ms | {desc} |"
                    )
            lines.append("")

    # Representative rank top compute hotspots in readable ms/us format
    rep_rank = waiters[0]["rank_key"] if waiters else (rows[0]["rank_key"] if rows else None)
    comp_hotspots = [h for h in hotspots if (rep_rank is None or h.get("rank_key") == rep_rank) and h.get("kind") == "compute"]
    if not comp_hotspots:
        comp_hotspots = [h for h in hotspots if (rep_rank is None or h.get("rank_key") == rep_rank)]
    if comp_hotspots:
        lines += ["", f"## 四、主要计算算子排行（以 {clean_text(_short_rank(rep_rank)) if rep_rank else '当前样本'} 为例）", "",
                  "| 算子名称 | 引擎 | 次数 | 累计耗时 | 单次中位 (P50) | PMU 关键线索 |", "|---|---|---:|---:|---:|---|"]
        for h in comp_hotspots[:8]:
            dist = h.get("distribution") or {}
            p50 = f"{float(dist['p50_ns']) / 1e3:.1f} us" if dist.get("p50_ns") is not None else "—"
            pmu = h.get("pmu_avg") or {}
            core = pmu.get("core", "—")
            clues = []
            if pmu.get("aic_mte2_ratio") is not None and float(pmu["aic_mte2_ratio"]) > 0:
                clues.append(f"MTE2搬运={float(pmu['aic_mte2_ratio'])*100:.0f}%")
            if pmu.get("aic_mac_ratio") is not None and float(pmu["aic_mac_ratio"]) > 0:
                clues.append(f"MAC计算={float(pmu['aic_mac_ratio'])*100:.0f}%")
            if pmu.get("cube_utilization") is not None and float(pmu["cube_utilization"]) > 0:
                clues.append(f"Cube利用={float(pmu['cube_utilization']):.1f}%")
            if not clues and pmu.get("aiv_vec_ratio") is not None and float(pmu["aiv_vec_ratio"]) > 0:
                clues.append(f"Vector={float(pmu['aiv_vec_ratio'])*100:.0f}%")
            lines.append(
                f"| {clean_text(h.get('name'))} | {clean_text(core)} | {h.get('count', 0)} | "
                f"{_fmt_ms(h.get('duration_ns'))} | {p50} | {clean_text('，'.join(clues) if clues else '无PMU')} |"
            )

    # Memory, SQLite HCCL, Group Mapping, and Cluster summaries when present
    mem_recs = anc.get("memory_record") or []
    op_mems = anc.get("operator_memory") or []
    mod_mems = anc.get("npu_module_mem") or []
    ms_mems = anc.get("msmemscope") or []
    mem_reconcile = anc.get("memory_reconciliation") or {}
    pinfos = anc.get("profiler_info") or []
    if mem_recs or op_mems or mod_mems or ms_mems or mem_reconcile:
        lines += ["", "## 四（续）、显存剖析摘要（Memory）", ""]
        if mem_recs:
            lines += ["| 卡 (Rank) | 峰值已分配 (Allocated) | 峰值预留 (Reserved) | 峰值活跃 (Active) | 峰值碎片率 |", "|---|---:|---:|---:|---:|"]
            for m in sorted(mem_recs, key=lambda x: x["rank_key"])[:16]:
                pa = f"{m['peak_allocated_mb']:.1f} MB" if m.get("peak_allocated_mb") is not None else "—"
                pr = f"{m['peak_reserved_mb']:.1f} MB" if m.get("peak_reserved_mb") is not None else "—"
                pact = f"{m['peak_active_mb']:.1f} MB" if m.get("peak_active_mb") is not None else "—"
                fr = f"{m['peak_fragmentation_pct']:.1f}%" if m.get("peak_fragmentation_pct") is not None else "—"
                lines.append(f"| {clean_text(_short_rank(m['rank_key']))} | {pa} | {pr} | {pact} | {fr} |")
        if mod_mems:
            mods = mod_mems[0].get("peak_reserved_by_module_mb") or {}
            if mods:
                lines.append("- **模块级峰值预留**：" + "，".join(f"{clean_text(k)}={v:.1f} MB" for k, v in sorted(mods.items(), key=lambda kv: -kv[1])))
        if op_mems:
            om = op_mems[0]
            lines.append(f"- **算子显存分配（{clean_text(_short_rank(om['rank_key']))}）**：未释放分配 {om.get('unreleased_count', 0)} 笔，合计 **{om.get('unreleased_total_mb', 0):.1f} MB**。")
            tops = om.get("top_allocators") or []
            if tops:
                lines += ["", "| Top 分配算子 | 次数 | 累计分配 | 单次最大 | 未释放 |", "|---|---:|---:|---:|---:|"]
                for op in tops[:6]:
                    lines.append(f"| {clean_text(op['name'])} | {op['count']} | {op['total_mb']:.2f} MB | {op['max_mb']:.2f} MB | {op['unreleased_mb']:.2f} MB |")
        if ms_mems:
            for ms in ms_mems[:2]:
                lines.append(
                    f"- **msMemScope 轨迹（{clean_text(ms['relative_locator'])}）**：MALLOC={ms['malloc_count']} / FREE={ms['free_count']}，"
                    f"未配对释放 **{ms['unpaired_malloc_count']} 笔（{ms['unpaired_malloc_mb']:.2f} MB）**，趋势 `{ms['curve_trend']}`，OOM 事件={ms['oom_event_count']}。"
                )
                for own in (ms.get("top_unreleased_owners") or [])[:4]:
                    lines.append(f"  - 未释放归属 `{clean_text(own['owner'])}`：{own['count']} 笔，合计 {own['unreleased_mb']:.2f} MB")
        if mem_reconcile:
            p3_w = mem_reconcile.get("p3_safetensors_total_mb")
            p4_w = mem_reconcile.get("p4_config_estimated_fp16_mb")
            tp_n = mem_reconcile.get("inferred_tp_size")
            p3_r = mem_reconcile.get("p3_per_rank_weight_mb")
            p4_r = mem_reconcile.get("p4_per_rank_fp16_mb")
            w_parts = []
            if p3_w is not None:
                tp_s = f"，按显式 TP={tp_n} 单卡≈{p3_r:.1f} MB" if (tp_n and p3_r is not None) else ""
                w_parts.append(f"P3 `.safetensors` 权重头合计 **{p3_w:.1f} MB**（{mem_reconcile.get('p3_shard_count', 0)} 分片{tp_s}）")
            if p4_w is not None:
                tp_s4 = f"，按 TP={tp_n} 单卡≈{p4_r:.1f} MB" if (tp_n and p4_r is not None) else ""
                w_parts.append(f"P4 `config.json` 理论 FP16 权重参考 {p4_w:.1f} MB{tp_s4}")
            if w_parts:
                scope_note = f"已按映射 TP={tp_n} 通信域换算单卡参考" if tp_n else "跨卡未按 TP 均分前仅作全局参考"
                lines.append("- **P0–P4 显存对账参考**：" + "；".join(w_parts) + f"（{scope_note}）。")
            for rk, rec in sorted((mem_reconcile.get("by_rank") or {}).items())[:4]:
                lines.append(
                    f"  - `{clean_text(_short_rank(rk))}`：PTA Allocated={rec.get('p0_p1_peak_allocated_mb')} MB + 碎片={rec.get('allocator_fragmentation_mb')} MB + "
                    f"非PTA模块(HCCL/GE)={rec.get('p0_non_pta_modules_mb')} MB = 非重叠已知合计 **{rec.get('known_non_overlapping_sum_mb')} MB**（残差={rec.get('residual_mb')} MB）"
                )
    elif pinfos and all(p.get("profile_memory") is False for p in pinfos):
        lines += ["", "## 四（续）、显存剖析状态", "", "- 本次采集配置 `profile_memory=false`，未导出显存记录（不适用，如需查显存/KV Cache 峰值请在下次采集开启 `profile_memory=True`）。"]

    sqlite_hccls = anc.get("sqlite_hccl") or []
    group_maps = anc.get("group_mapping") or []
    cluster_steps = anc.get("cluster_step_trace") or []
    cluster_bws = anc.get("cluster_comm_bandwidth") or []
    comm_mats = anc.get("communication_matrix") or []
    cra = anc.get("cross_rank_attribution") or {}
    if sqlite_hccls or group_maps or cluster_steps or cluster_bws or comm_mats or (cra and cra.get("classification") != "insufficient_evidence"):
        lines += ["", "## 四（续）、通信域与大集群/SQLite HCCL 详情", ""]
        if cra and cra.get("classification") != "insufficient_evidence":
            epb = cra.get("ep_load_balance") or {}
            ep_s = f"；计算 CV={epb['compute_cv_pct']}%（max/min={epb['compute_max_min_ratio']}x）" if epb else ""
            lines.append(
                f"- **跨卡快慢卡与慢链路正交归因**：判定 **`{clean_text(cra['classification'])}`**"
                f"（疑似慢卡={clean_text(', '.join(cra.get('straggler_ranks') or []) or '无')}；"
                f"等待卡={clean_text(', '.join(cra.get('waiter_ranks') or []) or '无')}{ep_s}；依据={clean_text(', '.join(cra.get('supporting_sources') or []))}）。"
            )
        gmap = {}
        for gm in group_maps:
            gmap.update(gm.get("groups") or {})
        if gmap:
            lines.append("- **已识别并行通信域映射**：" + "；".join(
                f"`{clean_text(gh[:16])}` → **{clean_text(info['group_name'])}** (ranks={clean_text(info['global_ranks'])})"
                for gh, info in list(gmap.items())[:8]
            ))
        for sh in sqlite_hccls[:4]:
            lines.append(f"- **{clean_text(_short_rank(sh['rank_key']))} SQLite HCCL 实例**（共 {sh['total_ops']} 条，含小任务表={sh['has_task_info']}）：")
            for inst in (sh.get("top_instances") or [])[:5]:
                glabel = (gmap.get(inst["group_hash"]) or {}).get("group_name") or inst["group_hash"]
                bw_s = f"{inst['transport_bw_gbs']} GB/s" if inst.get("transport_bw_gbs") is not None else "未知"
                lines.append(
                    f"  - `{clean_text(inst['op_name'])}`（组 `{clean_text(glabel)}`）：总耗时 {inst['elapse_ms']} ms，"
                    f"Notify Wait={inst['notify_wait_ms']} ms，搬运={inst['transport_ms']} ms（{inst['transport_mb']} MB，{bw_s}），"
                    f"门禁判定：**{inst['wait_gate']}**"
                )
        for cs in cluster_steps[:2]:
            lines.append(f"- **集群级汇总 (`{clean_text(cs['relative_locator'])}` 共 {cs['row_count']} 行)**：")
            if cs.get("computing_spread"):
                lines.append(f"  - Computing 跨度：最小 Rank {clean_text(cs['computing_spread']['min'][0])} ({cs['computing_spread']['min'][1]}) ~ 最大 Rank {clean_text(cs['computing_spread']['max'][0])} ({cs['computing_spread']['max'][1]})")
            if cs.get("comm_not_overlapped_spread"):
                lines.append(f"  - 暴露通信跨度：最小 Rank {clean_text(cs['comm_not_overlapped_spread']['min'][0])} ({cs['comm_not_overlapped_spread']['min'][1]}) ~ 最大 Rank {clean_text(cs['comm_not_overlapped_spread']['max'][0])} ({cs['comm_not_overlapped_spread']['max'][1]})")
            if cs.get("free_spread"):
                lines.append(f"  - Free 空隙跨度：最小 Rank {clean_text(cs['free_spread']['min'][0])} ({cs['free_spread']['min'][1]}) ~ 最大 Rank {clean_text(cs['free_spread']['max'][0])} ({cs['free_spread']['max'][1]})")
        for cb in cluster_bws[:2]:
            lines += ["", f"- **集群通信有效吞吐 vs 均值带宽（`{clean_text(cb['relative_locator'])}`）**：", "",
                      "| 通信域 | 链路类型 | 传输量 (MB) | 有效吞吐 (GB/s) | 均值带宽 (GB/s) | 小包/低带宽行数 |",
                      "|---|---|---:|---:|---:|---|"]
            for row in (cb.get("by_group_transport") or [])[:8]:
                glabel = (gmap.get(row["group"]) or {}).get("group_name") or row["group"]
                eff = f"{row['effective_bw_gbs']:.2f}" if row.get("effective_bw_gbs") is not None else "—"
                mean = f"{row['mean_bw_gbs']:.2f}" if row.get("mean_bw_gbs") is not None else "—"
                lines.append(f"| {clean_text(glabel)} | {clean_text(row['transport'])} | {row['total_size_mb']:.2f} | {eff} | {mean} | {row['small_packet_rows']} / {row['low_bw_rows']} |")
        for cm in comm_mats[:2]:
            if cm.get("slowest_links"):
                slow_s = "；".join(f"{lk['src_rank']}→{lk['dst_rank']}({lk['transport']}={lk['bw_gbs']} GB/s)" for lk in cm["slowest_links"][:4])
                lines.append(f"- **通信矩阵最慢链路样本**：{clean_text(slow_s)}")

    # Stream operator sequence patterns, candidate segments, advisor workbooks, Roofline, and DAG critical path
    sp_data = (anc.get("stream_patterns") or {}).get("by_rank") or {}
    if sp_data:
        sp_rank = rep_rank if rep_rank in sp_data else sorted(sp_data)[0]
        sp = sp_data[sp_rank]
        if sp.get("conversion_chain_count") or sp.get("small_burst_count") or sp.get("top_same_stream_pairs"):
            lines += ["", f"## 四（续）、同流算子序列与小算子簇扫描（{clean_text(_short_rank(sp_rank))}，未验证融合候选）", ""]
            lines.append(
                f"- **同流转换/Cast 链**：{sp.get('conversion_chain_count', 0)} 条（合计 {sp.get('conversion_chain_total_ms', 0)} ms）；"
                f"**小算子连续簇**（≤25 us 且间隔 ≤50 us）：{sp.get('small_burst_count', 0)} 簇（共 {sp.get('small_burst_kernels_total', 0)} 个算子，最长连续 {sp.get('max_burst_length', 0)} 个，合计 {sp.get('small_burst_total_ms', 0)} ms）。"
            )
            if sp.get("top_same_stream_pairs"):
                lines += ["", "| 同流高频相邻算子对 | 次数 | 累计耗时 | Stream |", "|---|---:|---:|---|"]
                for pair in sp["top_same_stream_pairs"][:6]:
                    lines.append(f"| {clean_text(' → '.join(pair['sequence']))} | {pair['count']} | {pair['duration_ms']} ms | {clean_text(','.join(pair['streams']))} |")

    cseg = anc.get("candidate_segments") or {}
    if cseg.get("candidate_segments"):
        lines += ["", "## 四（续）、候选分段与阶段切分（启发式参考）", ""]
        if cseg.get("note"):
            lines.append(f"- {clean_text(cseg['note'])}")
        for seg in cseg["candidate_segments"][:8]:
            lines.append(
                f"- `{clean_text(seg['segment_id'])}`（{clean_text(seg['source'])}）：**{clean_text(seg['regime'])}**，"
                f"时长 {seg['duration_ms']} ms，包含 {seg['event_count']} 个设备事件。"
            )

    cd_data = (anc.get("compute_diagnostics") or {}).get("by_rank") or {}
    if cd_data:
        cd_rank = rep_rank if rep_rank in cd_data else sorted(cd_data)[0]
        cd = cd_data[cd_rank]
        if any((cd.get("aicpu_fallbacks"), cd.get("double_dtype_fallbacks"), cd.get("dynamic_shape_candidates"),
                cd.get("low_block_dim_ops"), cd.get("mte2_bound_hints"), (cd.get("cast_transdata_storm") or {}).get("triggered"))):
            lines += ["", f"## 四（续）、计算诊断异常线索（{clean_text(_short_rank(cd_rank))}，未验证假设）", ""]
            if cd.get("aicpu_fallbacks"):
                top_a = ", ".join(f"{x['name']}({x['count']}x,{x['duration_ms']}ms)" for x in cd["aicpu_fallbacks"][:4])
                lines.append(f"- **AICPU 回退算子**（不含 HCCL 调度 {cd.get('hccl_schedule_aicpu_count', 0)} 次）：{clean_text(top_a)}")
            if cd.get("double_dtype_fallbacks"):
                top_d = ", ".join(f"{x['name']}({x['dtype']},{x['duration_ms']}ms)" for x in cd["double_dtype_fallbacks"][:4])
                lines.append(f"- **FP64/Double 精度回退风险**：{clean_text(top_d)}")
            if cd.get("dynamic_shape_candidates"):
                top_s = ", ".join(f"{x['name']}({x['distinct_shapes']}种Shape,{x['duration_ms']}ms)" for x in cd["dynamic_shape_candidates"][:4])
                lines.append(f"- **多 Shape/疑似动态 Shape 算子**：{clean_text(top_s)}")
            if cd.get("low_block_dim_ops"):
                top_b = ", ".join(f"{x['name']}(min_blockDim={x['min_block_dim']},{x['duration_ms']}ms)" for x in cd["low_block_dim_ops"][:4])
                lines.append(f"- **低 BlockDim（<8）AI Core 算子**：{clean_text(top_b)}")
            if cd.get("mte2_bound_hints"):
                top_m = ", ".join(f"{x['name']}(MTE2={x['avg_aic_mte2_ratio']},{x['duration_ms']}ms)" for x in cd["mte2_bound_hints"][:4])
                lines.append(f"- **高 MTE2 搬运占比算子**：{clean_text(top_m)}")
            storm = cd.get("cast_transdata_storm") or {}
            if storm.get("triggered"):
                lines.append(f"- **Cast/TransData/Transpose 频繁转换**：{storm['count']} 次，合计 {storm['duration_ms']} ms（占计算 {storm['share_of_compute_pct']}%）。")

    advisors = anc.get("advisor") or []
    if advisors:
        lines += ["", "## 四（续）、已有官方 Advisor 报表交叉参考（mstt_advisor）", ""]
        for adv in advisors[:3]:
            lines.append(f"- 文件 `{clean_text(adv['relative_locator'])}`（共 {adv['sheet_count']} 个工作表，仅作交叉参考）：")
            for tf in (adv.get("top_findings") or [])[:5]:
                imp = f"（耗时影响 {tf['time_impact_ms']} ms）" if tf.get("time_impact_ms") is not None else ""
                sug = f" → {tf['suggestion']}" if tf.get("suggestion") else ""
                lines.append(f"  - [{clean_text(tf['sheet_name'])}] **{clean_text(tf['title'])}**{clean_text(imp)}{clean_text(sug)}")
            for sh in (adv.get("sheets") or [])[:6]:
                lines.append(f"  - 工作表 **{clean_text(sh['sheet_name'])}**（类别 `{sh['category']}`，{sh['row_count']} 行）")
                for row in (sh.get("sample_rows") or [])[:2]:
                    preview = "，".join(f"{k}={v}" for k, v in list(row.items())[:4])
                    lines.append(f"    - {clean_text(preview)}")

    rf = anc.get("roofline") or {}
    if rf.get("status") == "ok" and rf.get("items"):
        mfu_parts = []
        if rf.get("aggregate_compute_mfu_pct") is not None:
            mfu_parts.append(f"匹配计算算子聚合 MFU ≈ **{rf['aggregate_compute_mfu_pct']}%**")
        if rf.get("aggregate_gemm_mfu_pct") is not None:
            mfu_parts.append(f"GEMM 聚合 MFU ≈ **{rf['aggregate_gemm_mfu_pct']}%**")
        mfu_note = ("；" + "，".join(mfu_parts)) if mfu_parts else ""
        lines += ["", f"## 四（续）、标称 Roofline 参考（显式指定芯片：{clean_text(rf['chip'])}）", "",
                  f"- 口径说明：{clean_text(rf.get('note', ''))}{mfu_note}", "",
                  "| 算子 | 类别 | 形状 | 精度 | 累计耗时 | 理论AI (Op/B) | 芯片拐点 | 标称位置 | 实测占比 (算力/带宽) |",
                  "|---|---|---|---|---:|---:|---:|---|---|"]
        for it in rf["items"][:8]:
            if it.get("roofline_status") == "nominal_reference":
                side_cn = "偏访存侧 (Memory)" if it["roofline_side"] == "memory_side_nominal" else "偏算力侧 (Compute)"
                pct_s = f"{it['nominal_peak_pct']}% / {it['nominal_hbm_bw_pct']}%"
                lines.append(
                    f"| {clean_text(it['name'])} | {clean_text(it.get('op_class', 'gemm'))} | {clean_text(it['shape'])} | {it['precision']} | {it['duration_ms']} ms | "
                    f"{it['arithmetic_intensity_ops_per_byte']} | {it['chip_ridge_point']} | {side_cn} | {pct_s} |"
                )

    dags = result.get("dags") or []
    if dags:
        lines += ["", "## 四（续）、多流 Event DAG 关键路径分析（dag）", ""]
        for dg in dags:
            cp = dg.get("critical_path") or {}
            rep_d = dg.get("aclgraph_replay") or {}
            lines.append(
                f"- **{clean_text(_short_rank(dg.get('rank_key')))}**（{dg.get('node_count', 0)} 个节点，{dg.get('stream_count', 0)} 条流，"
                f"同流 FIFO 边 {dg.get('fifo_edges', 0)} 条，显式跨流同步边 **{dg.get('explicit_cross_stream_edges', 0)}** 条）："
            )
            if cp:
                bd = cp.get("breakdown_ms") or {}
                lines.append(
                    f"  - 关键路径执行总长 **{cp.get('exec_duration_ms')} ms**（占窗口 {cp.get('exec_share_of_window_pct')}%），"
                    f"路径内空隙 {cp.get('edge_gap_ms')} ms；构成：计算 {bd.get('compute')} ms / 通信 {bd.get('communication')} ms / 其他 {bd.get('other')} ms。"
                )
                doms = "、".join(f"Stream {d['stream_id']} ({d['duration_ms']} ms)" for d in (cp.get("dominant_streams") or [])[:4])
                if doms:
                    lines.append(f"  - 主导关键流：{clean_text(doms)}；ACLGraph 重放标记：`{rep_d.get('replay_detected')}`。")

    bd_all = (anc.get("breakdown") or {}).get("by_rank") or {}
    if bd_all:
        bd_rank = rep_rank if rep_rank in bd_all else sorted(bd_all)[0]
        bd = bd_all[bd_rank]
        fw = bd.get("framework_hint") or {}
        sem = bd.get("semantic_blocks") or {}
        cons = sem.get("conservation") or {}
        lines += [
            "", f"## 四（续）、语义块归类与“端到端 → 阶段 → 稳态 Step”拆解（{clean_text(_short_rank(bd_rank))}）", "",
            f"- **场景提示**：框架 `{clean_text(fw.get('framework', 'unknown'))}` / 任务类型 `{clean_text(fw.get('task_type', 'unknown'))}`（置信度：`{clean_text(fw.get('confidence', 'unknown'))}`）；"
            f"算子守恒核对：分块求和 {cons.get('sum_block_activity_ms', 0)} ms == 设备活动总和 {cons.get('device_activity_sum_ms', 0)} ms（`conserved={cons.get('conserved')}`，多流并集忙时 {cons.get('device_busy_union_ms', 0)} ms）。",
        ]
        blocks = sem.get("blocks") or []
        if blocks:
            lines += ["", "| 语义块 | 核数 | 累计工作量 (ms) | 占比 | 块内 Union 忙时 (ms) | 代表算子 |", "|---|---:|---:|---:|---:|---|"]
            for blk in blocks[:8]:
                tops = "、".join(o["name"] for o in (blk.get("top_ops") or [])[:2])
                lines.append(
                    f"| {clean_text(blk['block'])} | {blk['kernel_count']} | {blk['activity_sum_ms']:.3f} | "
                    f"{blk['activity_share_pct']}% | {blk['union_busy_ms']:.3f} | {clean_text(tops)} |"
                )
        stg = bd.get("stage_decomposition") or {}
        if stg.get("stages"):
            lines += ["", f"- **阶段归因（数据源：`{clean_text(stg.get('source'))}`）**："]
            for s in stg["stages"][:6]:
                sh = f"（占跨度 {s['share_of_span_pct']}%）" if s.get("share_of_span_pct") is not None else ""
                lines.append(f"  - `{clean_text(s['stage'])}`：{s['count']} 次，累计 {s['total_ms']} ms{sh}")
        st = bd.get("step_decomposition") or {}
        if st.get("step_count"):
            if st.get("steady_state_available"):
                ss = st["steady_state_stats"]
                lines.append(
                    f"- **稳态 Step 统计**（共 {st['step_count']} 步：热身/非稳态 {st['warmup_step_count']} 步，稳态 **{st['steady_step_count']} 步**）："
                    f"均值 **{ss['mean_ms']} ms**，P50={ss['p50_ms']} ms，P90={ss['p90_ms']} ms，P99={ss['p99_ms']} ms，CV={ss['cv_pct']}%。"
                )
                for w in (st.get("warmup_steps") or [])[:4]:
                    lines.append(f"  - 剔除热身步 Step `{clean_text(w['step_id'])}`（{w['wall_ms']} ms，原因：`{clean_text(w['warmup_reason'])}`）")
                for an in (st.get("anomalies") or [])[:4]:
                    lines.append(f"  - ⚠️ 稳态漂移告警：Step `{clean_text(an['step_id'])}` 耗时 {an['wall_ms']} ms > 2×P50 ({an['p50_ms']} ms)")
            else:
                lines.append(f"- **单步统计**：共 {st['step_count']} 步（原因：`{clean_text(st.get('reason'))}`，需 ≥3 步才拆分热身与稳态）。")

    lines += ["", "## 五、建议下一步怎么查（按优先级，均未自动执行）", ""]
    if system_host_bound:
        lines.append("1. **P0（最高优先）排查全机 Host/CPU 下发瓶颈**：先对比关闭 `with_stack=true` 后的单步耗时（排除 30 万级 Python 栈采样开销）；其次排查高频小 CPU 算子（如数千次 `aten::empty`/`empty_tensor`/`record_event`/`wait_event`/`aten::view`），评估图模式（ACLGraph）/算子融合/减少临时张量与事件同步。")
        lines.append("2. **P1 消除 Host 瓶颈后再评估通信与慢卡**：当前单卡空窗与 7 卡等待本质是全机 Host 节拍叠加起跑相位差所致；压低 Host 开销后再观测真实计算/通信重叠。")
        lines.append("3. **P2 优化 Top 计算算子**：待整步降至百毫秒级后，再重点优化排名前列的计算算子（如高 MTE2 搬运占比的矩阵乘/MoE 算子）。")
    elif stragglers:
        s_names = "、".join(_short_rank(r["rank_key"]) for r in stragglers)
        lines.append(f"1. **P0（最高优先）对 {clean_text(s_names)} 及对比正常卡分别运行 `correlate`**：区分是单卡 Host 卡顿还是全机 Host 下发瓶颈；并核查 `with_stack=true` 开销与 CPU 绑核。")
        lines.append("2. **P1 消除慢卡后再看真实通信重叠**：解决同步等待后，再评估集合通信纯传输与计算的真实重叠空间。")
        lines.append("3. **P2 优化 Top 计算算子**：待单步耗时降回正常量级后，再重点看排名前列的计算算子（如高 MTE2 搬运占比的矩阵乘/MoE 算子）。")
    else:
        lines.append("1. **P0 核查最大耗时项**：优先围绕上表占比最高的环节（暴露通信、设备空窗或 Top 算子）结合已有离线产物进一步下钻。")
        lines.append("2. **P1 补齐缺失证据**：如需确认 CPU 调度、跨机时钟先后或算力/访存瓶颈，需由用户在包外提供对应的 Host 栈、公共时钟或芯片峰值依据。")

    lines += [
        "", "## 六、同目录其他文件说明", "",
        "- `summary.md`（本文件）：面向阅读的大白话核心结论与毫秒对照表。",
        "- `report.md`：完整工程审计报告（包含全部 `O-xxx` Observation ID、原始指标定义与限制清单）。",
        "- `result.json`：机器可读的完整结构化结果与校验哈希。",
    ]
    return "\n".join(lines) + "\n"


def _finalize_locked(run, generate_topics=False):
    context = load(run / "context.json"); verify_sources(context)
    if (run / "result.json").exists():
        result = load(run / "result.json")
        if result.get("context_hash") != context["context_hash"]:
            raise Error("CONTEXT_MISMATCH", "committed result context hash differs")
        for fname, expected_hash in result.get("artifacts", {}).items():
            fpath = run / fname
            if not fpath.exists() or hashlib.sha256(fpath.read_bytes()).hexdigest() != expected_hash:
                raise Error("ARTIFACT_CHANGED", f"committed artifact hash changed: {fname}")
        return result
    req = load(run / "request.json")
    if generate_topics:
        for name in req["topics"]:
            save(run / "topics" / (name + ".json"), validate_topic(run, topic_result(run, name)))
    topics = {}
    for name in TOPICS:
        p = run / "topics" / (name+".json")
        if name in req["topics"]:
            if not p.exists(): raise Error("MISSING_TOPIC_RESULT", "requested topic needs a structured receipt")
            topics[name] = validate_topic(run, load(p))
        else: topics[name] = {"topic_status": "not_requested", "findings": [], "reason_codes": []}
    states = [topics[x]["topic_status"] for x in req["topics"]]
    inv = load(run / "inventory.json")
    useful = any(x in {"completed", "limited"} for x in states) if states else bool(inv["sources"])
    quality = "unusable" if not useful else ("limited" if any(x not in {"completed", "not_applicable"} for x in states) or context.get("limitations") else "sufficient")
    if req.get("expected_ranks") is not None:
        expected = set(map(str, req["expected_ranks"])); observed = {r["rank_key"] for r in inv.get("ranks", [])}
        if expected != observed: quality = "limited" if useful else "unusable"
    correlations = []
    corr_dir = run / "correlations"
    if corr_dir.is_dir():
        for cf in sorted(corr_dir.glob("*.json")):
            correlations.append(load(cf))
    dags = []
    dag_dir = run / "dags"
    if dag_dir.is_dir():
        for df in sorted(dag_dir.glob("*.json")):
            dags.append(load(df))
    result = {"schema_version": "va-profile-result/1.0", "run_id": run.name, "execution_status": "completed", "analysis_quality": quality,
              "context_hash": context["context_hash"], "privacy": req["privacy"], "reasoning_mode": "evidence_rules",
              "topics": topics, "observations": load(run / "observations.json"), "limitations": context.get("limitations", []),
              **({"correlations": correlations} if correlations else {}),
              **({"dags": dags} if dags else {}),
              "provenance": {"package_version": __version__, "network_requests": 0, "npu_workloads": 0, "source_identity": context.get("source_identity", "metadata")}}
    report = render(result, context, inv)
    temporary = run / ".report.tmp"
    temporary.write_text(report, encoding="utf-8"); os.replace(temporary, run / "report.md")
    plain_summary = render_summary(result, context, inv)
    summary_tmp = run / ".summary.tmp"
    summary_tmp.write_text(plain_summary, encoding="utf-8"); os.replace(summary_tmp, run / "summary.md")
    result["artifacts"] = {
        "report.md": hashlib.sha256((run / "report.md").read_bytes()).hexdigest(),
        "summary.md": hashlib.sha256((run / "summary.md").read_bytes()).hexdigest(),
    }
    save(run / "result.json", result)  # The only terminal commit marker; written last.
    return result


def finalize(run, generate_topics=False):
    with locked(run):
        return _finalize_locked(run, generate_topics=generate_topics)


def run_correlate(run, rank_arg=None, min_gap_ms=1.0, top_gaps=10, max_calls=50, output_file=None):
    context = load(run / "context.json"); verify_sources(context)
    inv = load(run / "inventory.json")
    rows = [r for r in ((context.get("summary") or {}).get("rows") or []) if r.get("available")]
    if not rows:
        raise Error("INSUFFICIENT_DATA", "no available timed device window to correlate", 2)
    if rank_arg:
        matches = [r for r in rows if r["rank_key"] == rank_arg or r["rank_key"].endswith(":" + str(rank_arg))]
        if not matches:
            raise Error("INVALID_REQUEST", f"rank not found in frozen summary: {rank_arg}", 2)
        if len({m["rank_key"] for m in matches}) > 1:
            raise Error("INVALID_REQUEST", f"ambiguous rank selector; use full node:rank: {rank_arg}", 2)
        target_row = max(matches, key=lambda r: int(r.get("uncovered_observed_ns") or 0))
    else:
        target_row = max(rows, key=lambda r: int(r.get("uncovered_observed_ns") or 0))
    rank_key = target_row["rank_key"]
    sources = inv.get("sources") or []
    rank_sources = [s for s in sources if s.get("rank_key") == rank_key or rank_key in (s.get("rank_keys") or [])]
    db_src = next((s for s in rank_sources if s.get("format") == "sqlite"), None)
    trace_candidates = [
        s for s in rank_sources
        if s.get("format") == "json" and s.get("usage") == "inventory_only"
        and Path(s["path"]).stem.lower().startswith(("trace_view", "msprof"))
    ]
    trace_candidates.sort(key=lambda s: (not Path(s["path"]).stem.lower().startswith("trace_view"), s["path"]))
    trace_src = trace_candidates[0] if trace_candidates else None
    primary_src = next((s for s in rank_sources if s.get("usage") == "primary"), None)
    if not db_src and not trace_src:
        raise Error("UNSUPPORTED_CORRELATION", f"no SQLite DB or Chrome trace available for {rank_key}", 2)
    req = load(run / "request.json")
    timeout_s = req.get("budgets", {}).get("timeout_s", 300)
    spec = {
        "mode": "correlate",
        "rank_key": rank_key,
        "window": {"window_id": target_row["window_id"], "start_ns": str(target_row["start_ns"]), "end_ns": str(target_row["end_ns"])},
        "db_path": db_src["path"] if db_src else None,
        "trace_path": trace_src["path"] if (trace_src and not db_src) else None,
        "primary_path": primary_src["path"] if primary_src else None,
        "min_gap_ms": float(min_gap_ms),
        "top_gaps": int(top_gaps),
        "max_calls": int(max_calls),
        "timeout_s": timeout_s,
    }
    if output_file is not None:
        out_path = Path(output_file).expanduser().absolute()
        if str(output_file).startswith(("\\\\", "//")):
            raise Error("PATH_ESCAPE", "network paths are not supported", 2)
        for comp in (out_path, *out_path.parents):
            if comp.is_symlink() or (comp.exists() and getattr(comp.lstat(), "st_file_attributes", 0) & 0x400):
                raise Error("PATH_ESCAPE", "symlink/reparse output path not supported", 2)
        out_path = out_path.resolve()
        if out_path == run or out_path.is_relative_to(run):
            raise Error("OUTPUT_CONFLICT", "external --output must be outside the run directory", 2)
        with tempfile.TemporaryDirectory(prefix="correlate-") as scratch:
            sdir = Path(scratch)
            save(sdir / "corr-request.json", spec)
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(ROOT))
            proc = subprocess.Popen(
                [sys.executable, "-m", "ascend_rsi.worker", str(sdir / "corr-request.json"), str(sdir / "corr-result.json")],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", env=env, cwd=str(ROOT),
            )
            try:
                _, stderr = proc.communicate(timeout=timeout_s)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                proc.kill(); proc.wait(timeout=2)
                raise Error("QUERY_TIMEOUT", "correlation worker terminated", 1)
            if proc.returncode:
                raise Error("CORRELATION_FAILED", (stderr or "correlation worker failed")[-8000:])
            corr = load(sdir / "corr-result.json")
            corr["context_hash"] = context["context_hash"]
            save(out_path, corr)
            return corr, out_path
    with locked(run):
        if (run / "result.json").exists():
            raise Error("OUTPUT_CONFLICT", "finalized run is immutable; pass --output FILE or run correlate before finalize")
        save(run / "corr-worker-request.json", spec)
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(ROOT))
        with (run / "corr-worker.stdout.log").open("w", encoding="utf-8") as stdout, (run / "corr-worker.stderr.log").open("w", encoding="utf-8") as stderr:
            proc = subprocess.Popen(
                [sys.executable, "-m", "ascend_rsi.worker", str(run / "corr-worker-request.json"), str(run / "corr-worker-result.json")],
                stdout=stdout, stderr=stderr, env=env, cwd=str(ROOT),
            )
            try:
                code = proc.wait(timeout=timeout_s)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                proc.kill(); proc.wait(timeout=2)
                raise Error("QUERY_TIMEOUT", "correlation worker terminated", 1)
        if code:
            detail = (run / "corr-worker.stderr.log").read_text(encoding="utf-8", errors="replace")[-8000:]
            raise Error("CORRELATION_FAILED", detail or "correlation worker failed")
        corr = load(run / "corr-worker-result.json")
        corr["context_hash"] = context["context_hash"]
        safe = re.sub(r"[^a-zA-Z0-9._-]", "_", rank_key)
        dest = run / "correlations" / (safe + ".json")
        save(dest, corr)
        return corr, dest


def run_compare(baseline_dir, candidate_dir, output_dir, strict=False):
    from .compare import compare_runs, render_compare_report, render_compare_summary

    def checked(raw, must_exist=False):
        if str(raw).startswith(("\\\\", "//")):
            raise Error("PATH_ESCAPE", "network paths are not supported", 2)
        orig = Path(raw).expanduser().absolute()
        for comp in (orig, *orig.parents):
            if comp.is_symlink() or (comp.exists() and getattr(comp.lstat(), "st_file_attributes", 0) & 0x400):
                raise Error("PATH_ESCAPE", "symlink/reparse paths are not supported", 2)
        return orig.resolve(strict=must_exist)

    base = checked(baseline_dir, True)
    cand = checked(candidate_dir, True)
    out = checked(output_dir, False)
    if base == cand:
        raise Error("INVALID_REQUEST", "baseline and candidate run directories must differ", 2)
    for src in (base, cand):
        if out == src or out.is_relative_to(src) or src.is_relative_to(out):
            raise Error("PATH_ESCAPE", "compare output must be separate from baseline and candidate runs", 2)
    if out.exists():
        raise Error("OUTPUT_CONFLICT", "compare output directory already exists; use a new directory")

    base_ctx = load(base / "context.json")
    cand_ctx = load(cand / "context.json")
    base_inv = load(base / "inventory.json")
    cand_inv = load(cand / "inventory.json")
    base_res = load(base / "result.json") if (base / "result.json").exists() else None
    cand_res = load(cand / "result.json") if (cand / "result.json").exists() else None

    comp = compare_runs(
        base, cand,
        base_ctx=base_ctx, cand_ctx=cand_ctx,
        base_inv=base_inv, cand_inv=cand_inv,
        base_res=base_res, cand_res=cand_res,
        strict=strict,
    )
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    with locked(out):
        rep = render_compare_report(comp)
        rtmp = out / ".report.tmp"
        rtmp.write_text(rep, encoding="utf-8"); os.replace(rtmp, out / "report.md")
        summ = render_compare_summary(comp)
        stmp = out / ".summary.tmp"
        stmp.write_text(summ, encoding="utf-8"); os.replace(stmp, out / "summary.md")
        comp["artifacts"] = {
            "report.md": hashlib.sha256((out / "report.md").read_bytes()).hexdigest(),
            "summary.md": hashlib.sha256((out / "summary.md").read_bytes()).hexdigest(),
        }
        save(out / "result.json", comp)
    return comp, out


def run_dag(run, rank_arg=None, output_file=None):
    context = load(run / "context.json"); verify_sources(context)
    inv = load(run / "inventory.json")
    rows = [r for r in ((context.get("summary") or {}).get("rows") or []) if r.get("available")]
    if not rows:
        raise Error("INSUFFICIENT_DATA", "no available timed device window for DAG analysis", 2)
    if rank_arg:
        matches = [r for r in rows if r["rank_key"] == rank_arg or r["rank_key"].endswith(":" + str(rank_arg))]
        if not matches:
            raise Error("INVALID_REQUEST", f"rank not found in frozen summary: {rank_arg}", 2)
        if len({m["rank_key"] for m in matches}) > 1:
            raise Error("INVALID_REQUEST", f"ambiguous rank selector; use full node:rank: {rank_arg}", 2)
        target_row = max(matches, key=lambda r: int(r.get("observed_span_ns") or 0))
    else:
        target_row = max(rows, key=lambda r: int(r.get("observed_span_ns") or 0))
    rank_key = target_row["rank_key"]
    sources = inv.get("sources") or []
    rank_sources = [s for s in sources if s.get("rank_key") == rank_key or rank_key in (s.get("rank_keys") or [])]
    db_src = next((s for s in rank_sources if s.get("format") == "sqlite"), None)
    primary_src = next((s for s in rank_sources if s.get("usage") == "primary"), None)
    trace_candidates = [
        s for s in rank_sources
        if s.get("format") == "json" and s.get("usage") == "inventory_only"
        and Path(s["path"]).stem.lower().startswith(("trace_view", "msprof"))
    ]
    trace_candidates.sort(key=lambda s: (not Path(s["path"]).stem.lower().startswith("trace_view"), s["path"]))
    trace_src = trace_candidates[0] if trace_candidates else None
    if not db_src and not primary_src:
        raise Error("UNSUPPORTED_DAG", f"no SQLite DB or primary timeline available for {rank_key}", 2)
    req = load(run / "request.json")
    timeout_s = req.get("budgets", {}).get("timeout_s", 300)
    spec = {
        "mode": "dag",
        "rank_key": rank_key,
        "window": {"window_id": target_row["window_id"], "start_ns": str(target_row["start_ns"]), "end_ns": str(target_row["end_ns"])},
        "db_path": db_src["path"] if db_src else None,
        "primary_path": primary_src["path"] if (primary_src and not db_src) else None,
        "trace_path": trace_src["path"] if (trace_src and not db_src) else None,
        "timeout_s": timeout_s,
    }
    if output_file is not None:
        out_path = Path(output_file).expanduser().absolute()
        if str(output_file).startswith(("\\\\", "//")):
            raise Error("PATH_ESCAPE", "network paths are not supported", 2)
        for comp in (out_path, *out_path.parents):
            if comp.is_symlink() or (comp.exists() and getattr(comp.lstat(), "st_file_attributes", 0) & 0x400):
                raise Error("PATH_ESCAPE", "symlink/reparse output path not supported", 2)
        out_path = out_path.resolve()
        if out_path == run or out_path.is_relative_to(run):
            raise Error("OUTPUT_CONFLICT", "external --output must be outside the run directory", 2)
        with tempfile.TemporaryDirectory(prefix="dag-") as scratch:
            sdir = Path(scratch)
            save(sdir / "dag-request.json", spec)
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(ROOT))
            proc = subprocess.Popen(
                [sys.executable, "-m", "ascend_rsi.worker", str(sdir / "dag-request.json"), str(sdir / "dag-result.json")],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", env=env, cwd=str(ROOT),
            )
            try:
                _, stderr = proc.communicate(timeout=timeout_s)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                proc.kill(); proc.wait(timeout=2)
                raise Error("QUERY_TIMEOUT", "DAG worker terminated", 1)
            if proc.returncode:
                raise Error("DAG_FAILED", (stderr or "DAG worker failed")[-8000:])
            dag_res = load(sdir / "dag-result.json")
            dag_res["context_hash"] = context["context_hash"]
            save(out_path, dag_res)
            return dag_res, out_path
    with locked(run):
        if (run / "result.json").exists():
            raise Error("OUTPUT_CONFLICT", "finalized run is immutable; pass --output FILE or run dag before finalize")
        save(run / "dag-worker-request.json", spec)
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(ROOT))
        with (run / "dag-worker.stdout.log").open("w", encoding="utf-8") as stdout, (run / "dag-worker.stderr.log").open("w", encoding="utf-8") as stderr:
            proc = subprocess.Popen(
                [sys.executable, "-m", "ascend_rsi.worker", str(run / "dag-worker-request.json"), str(run / "dag-worker-result.json")],
                stdout=stdout, stderr=stderr, env=env, cwd=str(ROOT),
            )
            try:
                code = proc.wait(timeout=timeout_s)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                proc.kill(); proc.wait(timeout=2)
                raise Error("QUERY_TIMEOUT", "DAG worker terminated", 1)
        if code:
            detail = (run / "dag-worker.stderr.log").read_text(encoding="utf-8", errors="replace")[-8000:]
            raise Error("DAG_FAILED", detail or "DAG worker failed")
        dag_res = load(run / "dag-worker-result.json")
        dag_res["context_hash"] = context["context_hash"]
        safe = re.sub(r"[^a-zA-Z0-9._-]", "_", rank_key)
        dest = run / "dags" / (safe + ".json")
        save(dest, dag_res)
        return dag_res, dest


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    d = sub.add_parser("doctor"); d.add_argument("--package-root")
    i = sub.add_parser("inspect"); i.add_argument("--input", action="append", required=True); i.add_argument("--output", required=True); i.add_argument("--hash-sources", action="store_true")
    for name in ("prepare", "analyze"):
        c = sub.add_parser(name); c.add_argument("--request", required=True); c.add_argument("--resume", action="store_true"); c.add_argument("--chip"); c.add_argument("--anchor"); c.add_argument("--hash-sources", action="store_true")
        if name == "analyze": c.add_argument("--facts-only", action="store_true", required=True)
        w = c.add_mutually_exclusive_group(); w.add_argument("--full-range", action="store_true"); w.add_argument("--steps", nargs="+"); w.add_argument("--window-ns")
    t = sub.add_parser("topic"); t.add_argument("--run-dir", required=True); t.add_argument("--name", choices=TOPICS, required=True)
    v = sub.add_parser("validate-topic"); v.add_argument("--run-dir", required=True); v.add_argument("--result", required=True)
    cr = sub.add_parser("correlate"); cr.add_argument("--run-dir", required=True); cr.add_argument("--rank"); cr.add_argument("--min-gap-ms", type=float, default=1.0); cr.add_argument("--top-gaps", type=int, default=10); cr.add_argument("--max-calls", type=int, default=50); cr.add_argument("--output")
    dg = sub.add_parser("dag"); dg.add_argument("--run-dir", required=True); dg.add_argument("--rank"); dg.add_argument("--output")
    cp = sub.add_parser("compare"); cp.add_argument("--baseline", required=True); cp.add_argument("--candidate", required=True); cp.add_argument("--output", required=True); cp.add_argument("--strict", action="store_true")
    f = sub.add_parser("finalize"); f.add_argument("--run-dir", required=True)
    return p


def main(argv=None):
    try:
        args = parser().parse_args(argv)
        if args.command == "doctor":
            root = Path(args.package_root).resolve() if args.package_root else ROOT
            manifest = load(root / "package-manifest.json")
            print(json.dumps({"status": "ok", "package": manifest["name"], "version": __version__, "python": sys.version.split()[0], "mode": "cpu_offline", "external_backends": "optional_not_auto_installed"})); return 0
        if args.command in {"inspect", "prepare", "analyze"}:
            raw = {"input_roots": args.input, "output_root": args.output, "goal": "validate", "topics": []} if args.command == "inspect" else load(args.request)
            if args.command != "inspect":
                selection = None
                if args.full_range: selection = {"kind": "full_range", "confirmation": "explicit"}
                elif args.steps: selection = {"kind": "steps", "steps": args.steps}
                elif args.window_ns:
                    if ":" not in args.window_ns: raise Error("INVALID_WINDOW", "--window-ns must be START_NS:END_NS", 2)
                    a,b=args.window_ns.split(":",1); selection = {"kind":"time_range","start_ns":a,"end_ns":b}
                if selection:
                    if raw.get("window_selection") and raw["window_selection"] != selection: raise Error("INVALID_WINDOW", "request and CLI selections conflict", 2)
                    raw["window_selection"] = selection
                if getattr(args, "chip", None):
                    if raw.get("chip") and raw["chip"] != args.chip: raise Error("INVALID_REQUEST", "request and CLI --chip conflict", 2)
                    raw["chip"] = args.chip
                if getattr(args, "anchor", None):
                    if raw.get("anchor") and raw["anchor"] != args.anchor: raise Error("INVALID_REQUEST", "request and CLI --anchor conflict", 2)
                    raw["anchor"] = args.anchor
            if getattr(args, "hash_sources", False):
                raw["hash_sources"] = True
            req = request(raw)
            if args.command == "analyze" and any(x != "overview" for x in req["topics"]): raise Error("INVALID_REQUEST", "facts-only accepts overview; use prepare/topic for specialist checks", 2)
            run = prepare(req, getattr(args, "resume", False))
            if args.command == "prepare": print(json.dumps({"status":"facts_ready","run_dir":str(run)})); return 0
            result = finalize(run, generate_topics=True)
        elif args.command in {"topic", "validate-topic"}:
            run = Path(args.run_dir).resolve()
            with locked(run):
                if (run/"result.json").exists(): raise Error("OUTPUT_CONFLICT", "finalized run is immutable")
                value = topic_result(run,args.name) if args.command == "topic" else load(args.result)
                value = validate_topic(run,value)
                save(run/"topics"/(value["topic"]+".json"),value)
            print(json.dumps({"status":"topic_ready","topic":value["topic"],"topic_status":value["topic_status"]})); return 0
        elif args.command == "correlate":
            run = Path(args.run_dir).resolve()
            corr, dest = run_correlate(run, rank_arg=args.rank, min_gap_ms=args.min_gap_ms,
                                       top_gaps=args.top_gaps, max_calls=args.max_calls, output_file=args.output)
            print(json.dumps({"status": "correlation_ready", "rank_key": corr["rank_key"], "backend": corr["backend"],
                              "gaps_found": len(corr.get("device_gaps") or []), "correlation_path": str(dest)}))
            return 0
        elif args.command == "dag":
            run = Path(args.run_dir).resolve()
            dag_res, dest = run_dag(run, rank_arg=args.rank, output_file=args.output)
            cp = dag_res.get("critical_path") or {}
            print(json.dumps({"status": "dag_ready", "rank_key": dag_res["rank_key"], "backend": dag_res["backend"],
                              "streams": dag_res.get("stream_count", 0), "cross_stream_edges": dag_res.get("explicit_cross_stream_edges", 0),
                              "critical_path_ms": cp.get("exec_duration_ms"), "dag_path": str(dest)}))
            return 0
        elif args.command == "compare":
            result, out_dir = run_compare(args.baseline, args.candidate, args.output, strict=args.strict)
            print(json.dumps({"status": result["execution_status"], "analysis_quality": result["analysis_quality"],
                              "comparable": result.get("comparable", True),
                              "result_path": str(out_dir / "result.json"), "report_path": str(out_dir / "report.md"),
                              "summary_path": str(out_dir / "summary.md")}))
            if args.strict and not result.get("comparable", True):
                return 3
            return 2 if result["analysis_quality"] == "unusable" else 0
        else: result = finalize(Path(args.run_dir).resolve())
        out_dir = run if "run" in locals() else Path(args.run_dir).resolve()
        print(json.dumps({"status":result["execution_status"],"analysis_quality":result["analysis_quality"],
                          "result_path":str(out_dir/"result.json"),"report_path":str(out_dir/"report.md"),"summary_path":str(out_dir/"summary.md")}))
        return 2 if result["analysis_quality"] == "unusable" else 0
    except KeyboardInterrupt:
        print(json.dumps({"status":"interrupted","code":"INTERRUPTED"}),file=sys.stderr); return 130
    except Error as exc:
        print(json.dumps({"status":"failed","code":exc.code,"message":str(exc)}),file=sys.stderr); return exc.exit_code
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(json.dumps({"status":"failed","code":"INVALID_INPUT_OR_IO","message":str(exc)}),file=sys.stderr); return 1


if __name__ == "__main__":
    raise SystemExit(main())
