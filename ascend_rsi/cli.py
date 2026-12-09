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
TOPICS = ("overview", "compute", "communication", "schedule")
STATUSES = {"completed", "limited", "insufficient_data", "unsupported", "not_applicable", "failed", "not_requested"}
DEFAULT_BUDGETS = {"max_files": 10000, "max_depth": 8, "max_rows": 1000000, "max_total_rows": 4000000, "timeout_s": 300}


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
    topics = value.get("topics", list(TOPICS) if goal == "comprehensive" else ([] if goal == "validate" else [goal]))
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
    return {"schema_version": "va-profile-request/1.0", "input_roots": [str(p) for p in roots], "output_root": str(out),
            "goal": goal, "topics": topics, "window_selection": selection, "budgets": budgets, "top_n": top_n,
            "phase": value.get("phase", "unknown"), "privacy": privacy, "expected_ranks": value.get("expected_ranks")}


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


def observations(summary, sources):
    out = []
    for row in (summary or {}).get("rows", []):
        scope = {k: row.get(k) for k in ("rank_key", "window_id")}
        for k, v in row.items():
            if k.endswith("_ns") or k.endswith("_count"):
                out.append({"schema_version": "va-profile-observation/1.0", "observation_id": "O-" + digest([scope, k])[:16],
                            "metric_definition_id": "va-profile/1." + k, "value": wire(v, k), "unit": "ns" if k.endswith("_ns") else "count",
                            "scope": scope, "coverage": {"completeness": "unknown"},
                            "source_refs": [{"source_id": x["source_id"], "locator": {"kind": "window_filter", **scope}} for x in sources],
                            "method": "rank-local half-open intervals; clipped calls excluded from distributions",
                            "limitations": ["MISSING_OR_AMBIGUOUS_EVIDENCE"] if v is None else []})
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
        save(run / "inventory.json", bundle)
        save(run / "capabilities.json", bundle.get("capabilities", {}))
        if req["goal"] != "validate" and not req["window_selection"].get("kind") and bundle.get("event_count"):
            save(run / "checkpoint.json", {"stage": "awaiting_window"})
            raise Error("NEEDS_WINDOW", "select steps/time_range or explicitly confirm full_range", 3)
        all_limitations = list(dict.fromkeys([*bundle.get("limitations", []), *((data.get("summary") or {}).get("limitations") or [])]))
        context = {"schema_version": "va-profile-context/1.0", "sources": bundle["sources"], "ranks": bundle.get("ranks", []),
                   "capabilities": bundle.get("capabilities", {}), "window_selection": req["window_selection"], "phase": req["phase"],
                   "definitions_version": "1.0", "limitations": all_limitations, "framework": {"value": "vllm-ascend", "source": "user_scope"},
                   "versions": {"package": __version__}, "clock_relation": "unknown", "summary": data.get("summary")}
        obs = observations(data.get("summary"), bundle["sources"])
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


def _useful_evidence(context, inv):
    summary = context.get("summary") or {}
    rows = summary.get("rows") or []
    available_rows = [r for r in rows if r.get("available") and (r.get("event_count") or 0) > 0]
    useful_aggregates = [
        r for r in (inv.get("aggregate_rows") or [])
        if r.get("duration_ns") is not None or r.get("count") is not None
    ]
    return bool(available_rows), bool(useful_aggregates)


def topic_result(run, name):
    context = load(run / "context.json"); verify_sources(context)
    inv = load(run / "inventory.json"); obs = load(run / "observations.json")
    has_timeline, has_aggregate = _useful_evidence(context, inv)
    reasons = []; findings = []
    if name == "overview":
        if has_timeline:
            status = "completed"
        elif has_aggregate:
            status = "limited"; reasons.append("AGGREGATE_ONLY_NO_TIMELINE")
        else:
            status = "insufficient_data"; reasons.append("NO_TIMED_OR_NUMERIC_EVIDENCE")
    elif name == "compute":
        reasons.append("BOUND_REQUIRES_VERIFIED_PMU_AND_PEAK")
        if has_timeline or has_aggregate:
            status = "limited"
            if not has_timeline:
                reasons.append("AGGREGATE_ONLY_NO_TIMELINE")
        else:
            status = "insufficient_data"; reasons.append("NO_TIMED_OR_NUMERIC_EVIDENCE")
    elif name == "communication":
        caps = context.get("capabilities", {})
        if not caps.get("communication"):
            status = "insufficient_data"; reasons.append("COMMUNICATION_COVERAGE_UNKNOWN")
        elif not has_timeline:
            status = "insufficient_data"; reasons.append("NO_TIMED_OR_NUMERIC_EVIDENCE")
        else:
            status = "limited"; reasons.extend(["CLOCK_RELATION_UNKNOWN", "TRANSPORT_CAUSE_NOT_PROVEN"])
    elif name == "schedule":
        reasons.append("HOST_LAUNCH_CHAIN_REQUIRED")
        if has_timeline:
            status = "limited"
            for ob in obs:
                if ob["metric_definition_id"].endswith("uncovered_observed_ns") and ob["value"] is not None and int(ob["value"]) > 0:
                    findings.append({"finding_id": "F-"+ob["observation_id"], "kind": "hypothesis", "claim_code": "DEVICE_GAP_NOT_YET_HOST_BOUND",
                                     "summary": "Observed gap requires all-stream coverage and a unique host-launch chain before attribution.",
                                     "observation_refs": [ob["observation_id"]], "scope": ob["scope"], "confidence": "low",
                                     "verification_state": "unverified", "counter_evidence": [], "next_checks": ["Inspect existing host/launch and communication evidence; do not recollect automatically."]})
        else:
            status = "insufficient_data"; reasons.append("NO_TIMED_OR_NUMERIC_EVIDENCE")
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
        if state == "supported":
            raise Error("UNSUPPORTED_CLAIM", "preview has no qualified host/PMU/transport causal correlator; retain an unverified hypothesis", 2)
        if finding["kind"] == "fact":
            if finding.get("claim_code") != "OBSERVED_METRIC":
                raise Error("UNSUPPORTED_CLAIM", "fact claims must use the registered OBSERVED_METRIC template", 2)
            finding["summary"] = "Registered measured observation; see the referenced metric, scope and source."
        refs = finding.get("observation_refs", [])
        if not refs or any(x not in obs for x in refs): raise Error("DANGLING_EVIDENCE", "finding must cite registered observations", 2)
        if any(obs[x]["scope"] != finding.get("scope") for x in refs): raise Error("SCOPE_MISMATCH", "finding and evidence scopes differ", 2)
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
    lines += ["", "## 限制与后续验证", "", "- 缺少 Host/PMU/公共时钟等证据时，不确认 CPU 根因、硬件饱和或慢链路。", "- 如需补证，只建议读取已有离线产物；不自动采集或改环境。"]
    lines.extend('- '+clean_text(x) for x in result.get('limitations', []))
    return '\n'.join(lines)+'\n'


def _finalize_locked(run, generate_topics=False):
    context = load(run / "context.json"); verify_sources(context)
    if (run / "result.json").exists():
        result = load(run / "result.json")
        if result.get("context_hash") != context["context_hash"]:
            raise Error("CONTEXT_MISMATCH", "committed result context hash differs")
        if hashlib.sha256((run / "report.md").read_bytes()).hexdigest() != result["artifacts"]["report.md"]:
            raise Error("ARTIFACT_CHANGED", "committed report hash changed")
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
    result = {"schema_version": "va-profile-result/1.0", "run_id": run.name, "execution_status": "completed", "analysis_quality": quality,
              "context_hash": context["context_hash"], "privacy": req["privacy"], "reasoning_mode": "evidence_rules",
              "topics": topics, "observations": load(run / "observations.json"), "limitations": context.get("limitations", []),
              "provenance": {"package_version": __version__, "network_requests": 0, "npu_workloads": 0, "source_identity": "metadata"}}
    report = render(result, context, inv)
    temporary = run / ".report.tmp"
    temporary.write_text(report, encoding="utf-8"); os.replace(temporary, run / "report.md")
    result["artifacts"] = {"report.md": hashlib.sha256((run / "report.md").read_bytes()).hexdigest()}
    save(run / "result.json", result)  # The only terminal commit marker; written last.
    return result


def finalize(run, generate_topics=False):
    with locked(run):
        return _finalize_locked(run, generate_topics=generate_topics)


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    d = sub.add_parser("doctor"); d.add_argument("--package-root")
    i = sub.add_parser("inspect"); i.add_argument("--input", action="append", required=True); i.add_argument("--output", required=True)
    for name in ("prepare", "analyze"):
        c = sub.add_parser(name); c.add_argument("--request", required=True); c.add_argument("--resume", action="store_true")
        if name == "analyze": c.add_argument("--facts-only", action="store_true", required=True)
        w = c.add_mutually_exclusive_group(); w.add_argument("--full-range", action="store_true"); w.add_argument("--steps", nargs="+"); w.add_argument("--window-ns")
    t = sub.add_parser("topic"); t.add_argument("--run-dir", required=True); t.add_argument("--name", choices=TOPICS, required=True)
    v = sub.add_parser("validate-topic"); v.add_argument("--run-dir", required=True); v.add_argument("--result", required=True)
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
        else: result = finalize(Path(args.run_dir).resolve())
        print(json.dumps({"status":result["execution_status"],"analysis_quality":result["analysis_quality"],"result_path":str(run/"result.json") if 'run' in locals() else str(Path(args.run_dir)/"result.json")}))
        return 2 if result["analysis_quality"] == "unusable" else 0
    except KeyboardInterrupt:
        print(json.dumps({"status":"interrupted","code":"INTERRUPTED"}),file=sys.stderr); return 130
    except Error as exc:
        print(json.dumps({"status":"failed","code":exc.code,"message":str(exc)}),file=sys.stderr); return exc.exit_code
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(json.dumps({"status":"failed","code":"INVALID_INPUT_OR_IO","message":str(exc)}),file=sys.stderr); return 1


if __name__ == "__main__":
    raise SystemExit(main())
