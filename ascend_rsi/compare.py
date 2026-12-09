"""Offline two-run profiling comparison (`baseline` vs `candidate`) with fairness gates.

Produces the same three-artifact delivery contract in an independent output directory:
- summary.md: plain-language Chinese before/after comparison
- report.md: auditable metric & operator delta tables
- result.json: structured va-profile-compare/1.0 result with SHA-256 artifact hashes
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from . import __version__


def _ms(ns_val: int | float | None) -> float | None:
    return None if ns_val is None else round(float(ns_val) / 1_000_000.0, 3)


def _delta(base: int | float | None, cand: int | float | None) -> dict[str, Any]:
    if base is None or cand is None:
        return {"baseline": base, "candidate": cand, "delta": None, "pct": None}
    b, c = float(base), float(cand)
    diff = c - b
    pct = round(diff * 100.0 / b, 2) if b != 0 else None
    return {"baseline": round(b, 3), "candidate": round(c, 3), "delta": round(diff, 3), "pct": pct}


def _short_rank(rank_key: str) -> str:
    if ":" in str(rank_key):
        _, rid = str(rank_key).rsplit(":", 1)
        return f"Rank {rid}" if rid != "unknown" else str(rank_key)
    return str(rank_key)


def _index_rows(ctx: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Map rank suffix (or full rank_key) -> primary available window row."""
    rows = [r for r in ((ctx.get("summary") or {}).get("rows") or []) if r.get("available")]
    by_full = {r["rank_key"]: r for r in rows}
    if len(by_full) == len(rows):
        # Also allow matching across nodes by rank_id if node_id changed between runs.
        return by_full
    return by_full


def _match_ranks(base_rows: dict[str, dict[str, Any]], cand_rows: dict[str, dict[str, Any]]):
    exact = sorted(set(base_rows) & set(cand_rows))
    if exact:
        return [(rk, base_rows[rk], cand_rows[rk]) for rk in exact], "exact_rank_key"
    # Fallback: match by rank_id suffix when baseline/candidate ran on different hostnames.
    b_by_id = {rk.rsplit(":", 1)[-1]: (rk, r) for rk, r in base_rows.items()}
    c_by_id = {rk.rsplit(":", 1)[-1]: (rk, r) for rk, r in cand_rows.items()}
    shared = sorted(set(b_by_id) & set(c_by_id))
    return [(f"rank:{rid}", b_by_id[rid][1], c_by_id[rid][1]) for rid in shared], "rank_id_suffix_only"


def _norm_variant_attr(value: Any) -> str:
    text = str(value or "unknown").strip()
    return text if text else "unknown"


def _aggregate_hotspots(ctx: dict[str, Any], rank_filter: set[str] | None = None) -> dict[tuple[str, str, str, str, str], dict[str, Any]]:
    """Aggregate hotspots preserving shape/dtype/format variant boundaries."""
    out: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
    for h in (ctx.get("summary") or {}).get("hotspots") or []:
        if rank_filter and h.get("rank_key") not in rank_filter:
            continue
        key = (
            _norm_variant_attr(h.get("kind")),
            _norm_variant_attr(h.get("name")),
            _norm_variant_attr(h.get("shape")),
            _norm_variant_attr(h.get("dtype")),
            _norm_variant_attr(h.get("format")),
        )
        b = out.setdefault(key, {
            "kind": key[0], "name": key[1], "shape": key[2], "dtype": key[3], "format": key[4],
            "count": 0, "duration_ns": 0,
        })
        b["count"] += int(h.get("count") or 0)
        b["duration_ns"] += int(h.get("duration_ns") or 0)
    return out


def compare_runs(
    base_dir: Path,
    cand_dir: Path,
    *,
    base_ctx: dict[str, Any],
    cand_ctx: dict[str, Any],
    base_inv: dict[str, Any],
    cand_inv: dict[str, Any],
    base_res: dict[str, Any] | None = None,
    cand_res: dict[str, Any] | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    warnings: list[str] = []
    incomparable_reasons: list[str] = []
    b_rows = _index_rows(base_ctx)
    c_rows = _index_rows(cand_ctx)
    matched, match_mode = _match_ranks(b_rows, c_rows)
    if not matched:
        incomparable_reasons.append("no_matched_ranks")
    if match_mode == "rank_id_suffix_only" and matched:
        warnings.append("Baseline and candidate have different node IDs; ranks matched by rank_id suffix only")
    if len(b_rows) != len(c_rows) or len(matched) != len(b_rows):
        msg = f"Rank coverage differs: baseline={len(b_rows)}, candidate={len(c_rows)}, matched={len(matched)}"
        warnings.append(msg)
        incomparable_reasons.append("rank_coverage_mismatch")
    b_wkind = (base_ctx.get("window_selection") or {}).get("kind")
    c_wkind = (cand_ctx.get("window_selection") or {}).get("kind")
    if b_wkind != c_wkind:
        warnings.append("Window selection kinds differ between baseline and candidate")
        incomparable_reasons.append("window_kind_mismatch")

    b_sig = base_ctx.get("input_signature")
    c_sig = cand_ctx.get("input_signature")
    if b_sig and c_sig and b_sig != c_sig:
        warnings.append(f"Input signatures differ: baseline={b_sig!r}, candidate={c_sig!r}")
        incomparable_reasons.append("input_signature_mismatch")
    elif bool(b_sig) != bool(c_sig):
        warnings.append("Input signature declared on only one run; workload equality is unverified")
        if strict:
            incomparable_reasons.append("input_signature_incomplete")
    elif strict and not b_sig and not c_sig:
        warnings.append("Strict comparability enabled without input_signature on either run")
        incomparable_reasons.append("input_signature_missing")

    b_phase = str(base_ctx.get("phase") or "unknown")
    c_phase = str(cand_ctx.get("phase") or "unknown")
    if b_phase != "unknown" and c_phase != "unknown" and b_phase != c_phase:
        warnings.append(f"Declared phases differ: baseline={b_phase}, candidate={c_phase}")
        incomparable_reasons.append("phase_mismatch")

    mismatched_windows = [
        f"{label}({br.get('window_id')}!={cr.get('window_id')})"
        for label, br, cr in matched
        if br.get("window_id") != cr.get("window_id")
    ]
    if mismatched_windows:
        warnings.append("Matched rank window_ids differ: " + ", ".join(mismatched_windows[:6]))
        if strict:
            incomparable_reasons.append("window_id_mismatch")

    if strict and warnings and not incomparable_reasons:
        incomparable_reasons.append("strict_comparability_warning")

    rank_deltas = []
    metrics = ("observed_span_ns", "device_busy_union_ns", "compute_union_ns", "comm_union_ns", "exposed_comm_ns", "uncovered_observed_ns")
    for label, br, cr in matched:
        entry = {"rank": label, "baseline_window": br.get("window_id"), "candidate_window": cr.get("window_id"), "metrics_ms": {}}
        for m in metrics:
            entry["metrics_ms"][m[:-3]] = _delta(_ms(br.get(m)), _ms(cr.get(m)))
        rank_deltas.append(entry)

    # Overall worst-rank (step wall-time proxy) and mean-rank summary across matched ranks.
    overall_ms = {}
    if matched:
        for m in metrics:
            b_vals = [int(br[m]) for _, br, _ in matched if br.get(m) is not None]
            c_vals = [int(cr[m]) for _, _, cr in matched if cr.get(m) is not None]
            if b_vals and c_vals:
                b_ref = max(b_vals) if m == "observed_span_ns" else sum(b_vals) / len(b_vals)
                c_ref = max(c_vals) if m == "observed_span_ns" else sum(c_vals) / len(c_vals)
                overall_ms[m[:-3]] = _delta(_ms(b_ref), _ms(c_ref))

    # Hotspot diffs across matched ranks (representative: sum across matched ranks, divided by matched count).
    b_rank_keys = {br["rank_key"] for _, br, _ in matched}
    c_rank_keys = {cr["rank_key"] for _, _, cr in matched}
    b_ops = _aggregate_hotspots(base_ctx, b_rank_keys or None)
    c_ops = _aggregate_hotspots(cand_ctx, c_rank_keys or None)
    denom = max(len(matched), 1)
    op_diffs = []
    for key in sorted(set(b_ops) | set(c_ops)):
        bo = b_ops.get(key)
        co = c_ops.get(key)
        b_ms = round(bo["duration_ns"] / 1e6 / denom, 3) if bo else 0.0
        c_ms = round(co["duration_ns"] / 1e6 / denom, 3) if co else 0.0
        diff_ms = round(c_ms - b_ms, 3)
        pct = round(diff_ms * 100.0 / b_ms, 2) if b_ms > 0 else None
        status = "added" if bo is None else ("removed" if co is None else ("improved" if diff_ms < 0 else ("regressed" if diff_ms > 0 else "unchanged")))
        op_diffs.append({
            "kind": key[0], "name": key[1], "shape": key[2], "dtype": key[3], "format": key[4], "status": status,
            "baseline_avg_ms": b_ms, "candidate_avg_ms": c_ms,
            "delta_ms": diff_ms, "pct": pct,
            "baseline_count": bo["count"] if bo else 0, "candidate_count": co["count"] if co else 0,
        })
    top_improved = sorted([x for x in op_diffs if x["delta_ms"] < 0], key=lambda x: x["delta_ms"])[:10]
    top_regressed = sorted([x for x in op_diffs if x["delta_ms"] > 0], key=lambda x: -x["delta_ms"])[:10]

    # Memory delta if both runs captured memory_record.
    b_mem = (base_inv.get("ancillary") or {}).get("memory_record") or []
    c_mem = (cand_inv.get("ancillary") or {}).get("memory_record") or []
    memory_delta = None
    if b_mem and c_mem:
        b_alloc = max((m["peak_allocated_mb"] for m in b_mem if m.get("peak_allocated_mb") is not None), default=None)
        c_alloc = max((m["peak_allocated_mb"] for m in c_mem if m.get("peak_allocated_mb") is not None), default=None)
        b_resv = max((m["peak_reserved_mb"] for m in b_mem if m.get("peak_reserved_mb") is not None), default=None)
        c_resv = max((m["peak_reserved_mb"] for m in c_mem if m.get("peak_reserved_mb") is not None), default=None)
        memory_delta = {
            "peak_allocated_mb": _delta(b_alloc, c_alloc),
            "peak_reserved_mb": _delta(b_resv, c_resv),
        }

    # Host correlation delta if both finalized results carry correlations.
    host_delta = None
    b_corrs = (base_res or {}).get("correlations") or []
    c_corrs = (cand_res or {}).get("correlations") or []
    if b_corrs and c_corrs:
        b_cpu = [float((c.get("host_summary") or {}).get("cpu_op_total_ms")) for c in b_corrs if (c.get("host_summary") or {}).get("cpu_op_total_ms") is not None]
        c_cpu = [float((c.get("host_summary") or {}).get("cpu_op_total_ms")) for c in c_corrs if (c.get("host_summary") or {}).get("cpu_op_total_ms") is not None]
        if b_cpu and c_cpu:
            host_delta = {"cpu_op_total_ms_avg": _delta(sum(b_cpu) / len(b_cpu), sum(c_cpu) / len(c_cpu))}

    comparable = not incomparable_reasons
    quality = "unusable" if (not matched or (strict and not comparable)) else ("limited" if warnings else "sufficient")
    return {
        "schema_version": "va-profile-compare/1.0",
        "execution_status": "completed",
        "analysis_quality": quality,
        "comparable": comparable,
        "strict_mode": bool(strict),
        "incomparable_reasons": incomparable_reasons,
        "baseline": {
            "run_dir": base_dir.name, "context_hash": base_ctx.get("context_hash"),
            "rank_count": len(b_rows), "input_signature": b_sig,
        },
        "candidate": {
            "run_dir": cand_dir.name, "context_hash": cand_ctx.get("context_hash"),
            "rank_count": len(c_rows), "input_signature": c_sig,
        },
        "match_mode": match_mode,
        "matched_rank_count": len(matched),
        "overall_ms": overall_ms,
        "rank_deltas": rank_deltas,
        "top_improved_ops": top_improved,
        "top_regressed_ops": top_regressed,
        "memory_delta": memory_delta,
        "host_delta": host_delta,
        "comparability_warnings": warnings,
        "provenance": {"package_version": __version__, "network_requests": 0, "npu_workloads": 0},
    }


def _op_label(op: dict[str, Any]) -> str:
    name = str(op.get("name", "unknown")).replace("|", "/")
    shape = str(op.get("shape") or "unknown").strip('"').replace("|", "/")
    dtype = str(op.get("dtype") or "unknown").replace("|", "/")
    if shape and shape != "unknown":
        tag = f"{name} [{shape[:40]}]"
        if dtype and dtype != "unknown":
            tag += f" ({dtype[:20]})"
        return tag
    return name


def render_compare_summary(comp: dict[str, Any]) -> str:
    """Plain-language Chinese before-vs-after comparison report."""
    lines = ["# Profiling 双次对比大白话报告（优化前 vs 优化后）", "", "## 一、一句话结论", ""]
    ov = comp.get("overall_ms") or {}
    span = ov.get("observed_span")
    if not span or span.get("delta") is None:
        lines.append("- 未找到可对齐比较的 Rank 时间窗口，无法计算前后耗时变化。")
    else:
        d = span["delta"]; pct = span["pct"]
        if d < 0:
            verdict = f"**整体变快了 {abs(d):.2f} ms（改善 {abs(pct):.1f}%）**" if pct is not None else f"**整体变快了 {abs(d):.2f} ms**"
        elif d > 0:
            verdict = f"**整体变慢了 +{d:.2f} ms（退化 +{pct:.1f}%）**" if pct is not None else f"**整体变慢了 +{d:.2f} ms**"
        else:
            verdict = "**整体耗时基本持平（0.00 ms 变化）**"
        lines.append(
            f"- 对比基准 `{comp['baseline']['run_dir']}` → 候选 `{comp['candidate']['run_dir']}`（对齐 {comp['matched_rank_count']} 张卡）："
            f"整步最慢卡跨度从 **{span['baseline']:.2f} ms** 变为 **{span['candidate']:.2f} ms**，{verdict}。"
        )
    if comp.get("comparability_warnings"):
        lines.append(f"- **可比性提醒**：{'；'.join(comp['comparability_warnings'])}。")
    lines.append("- **边界声明**：本对比仅基于已有离线产物计算，不代表在未覆盖负载或生产环境下的通用收益承诺。")

    if ov:
        labels = [
            ("observed_span", "整步最慢卡跨度"),
            ("device_busy_union", "平均设备忙时 (Union)"),
            ("compute_union", "平均纯计算耗时"),
            ("comm_union", "平均集合通信耗时"),
            ("exposed_comm", "平均暴露通信耗时"),
            ("uncovered_observed", "平均全流空窗耗时"),
        ]
        lines += ["", "## 二、核心指标前后对比", "", "| 指标 | 优化前 (Baseline) | 优化后 (Candidate) | 变化 (ms) | 变化幅度 |", "|---|---:|---:|---:|---:|"]
        for key, cn in labels:
            item = ov.get(key)
            if not item or item.get("baseline") is None:
                continue
            pct_str = f"{item['pct']:+.1f}%" if item.get("pct") is not None else "—"
            lines.append(f"| {cn} | {item['baseline']:.2f} ms | {item['candidate']:.2f} ms | {item['delta']:+.2f} ms | {pct_str} |")

    mem = comp.get("memory_delta")
    if mem:
        lines += ["", "## 三、显存峰值变化", ""]
        for k, cn in (("peak_allocated_mb", "峰值已分配显存 (Allocated)"), ("peak_reserved_mb", "峰值预留显存 (Reserved)")):
            it = mem.get(k)
            if it and it.get("delta") is not None:
                lines.append(f"- **{cn}**：{it['baseline']:.2f} MB → {it['candidate']:.2f} MB（{it['delta']:+.2f} MB / {it['pct']:+.1f}%）")

    hd = comp.get("host_delta")
    if hd and (hd.get("cpu_op_total_ms_avg") or {}).get("delta") is not None:
        it = hd["cpu_op_total_ms_avg"]
        lines += ["", "## 四、Host 侧 CPU 算子开销变化", "",
                  f"- 平均 `cpu_op` 累计耗时：{it['baseline']:.2f} ms → {it['candidate']:.2f} ms（{it['delta']:+.2f} ms / {it['pct']:+.1f}%）"]

    if comp.get("top_improved_ops"):
        lines += ["", "## 显著变快的算子（Top 8）", "", "| 算子 | 类别 | 优化前 | 优化后 | 变化 |", "|---|---|---:|---:|---:|"]
        for op in comp["top_improved_ops"][:8]:
            pct_s = f"{op['pct']:+.1f}%" if op.get("pct") is not None else op["status"]
            lines.append(f"| {_op_label(op)} | {op['kind']} | {op['baseline_avg_ms']:.2f} ms | {op['candidate_avg_ms']:.2f} ms | {op['delta_ms']:+.2f} ms ({pct_s}) |")

    if comp.get("top_regressed_ops"):
        lines += ["", "## 显著变慢/新增的算子（Top 8）", "", "| 算子 | 类别 | 优化前 | 优化后 | 变化 |", "|---|---|---:|---:|---:|"]
        for op in comp["top_regressed_ops"][:8]:
            pct_s = f"{op['pct']:+.1f}%" if op.get("pct") is not None else op["status"]
            lines.append(f"| {_op_label(op)} | {op['kind']} | {op['baseline_avg_ms']:.2f} ms | {op['candidate_avg_ms']:.2f} ms | {op['delta_ms']:+.2f} ms ({pct_s}) |")

    lines += ["", "## 同目录文件说明", "",
              "- `summary.md`（本文件）：大白话前后对比结论。",
              "- `report.md`：逐卡对比与审计明细。",
              "- `result.json`：机器可读结构化对比结果与 SHA-256 校验哈希。"]
    return "\n".join(lines) + "\n"


def render_compare_report(comp: dict[str, Any]) -> str:
    """Auditable technical comparison report."""
    lines = [
        "# Profiling 双次对比审计报告", "",
        f"- 执行状态：{comp['execution_status']}；分析质量：{comp['analysis_quality']}；可比性：{comp.get('comparable', True)}；匹配模式：{comp['match_mode']}（{comp['matched_rank_count']} 卡）。",
        f"- Baseline：`{comp['baseline']['run_dir']}`（context_hash=`{comp['baseline']['context_hash']}`）",
        f"- Candidate：`{comp['candidate']['run_dir']}`（context_hash=`{comp['candidate']['context_hash']}`）", "",
        "## 逐卡核心指标变化 (ms)", "",
        "| Rank | Span Δ | Compute Δ | Comm Δ | Exposed Comm Δ | Uncovered Gap Δ |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for rd in comp.get("rank_deltas") or []:
        m = rd["metrics_ms"]
        def fmt(k):
            v = m.get(k)
            if not v or v.get("delta") is None:
                return "—"
            return f"{v['delta']:+.2f} ({v['pct']:+.1f}%)" if v.get("pct") is not None else f"{v['delta']:+.2f}"
        lines.append(f"| {_short_rank(rd['rank'])} | {fmt('observed_span')} | {fmt('compute_union')} | {fmt('comm_union')} | {fmt('exposed_comm')} | {fmt('uncovered_observed')} |")
    if comp.get("incomparable_reasons"):
        lines += ["", "## 不可比阻塞项", ""]
        lines.extend(f"- {r}" for r in comp["incomparable_reasons"])
    if comp.get("comparability_warnings"):
        lines += ["", "## 可比性警告", ""]
        lines.extend(f"- {w}" for w in comp["comparability_warnings"])
    return "\n".join(lines) + "\n"
