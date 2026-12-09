"""Zero-dependency offline mstt_advisor .xlsx reader and explicit --chip Roofline reference.

Invariants:
- Pure stdlib zipfile + xml.etree.ElementTree with strict ZIP-bomb uncompressed size cap.
- Advisor sheets are cross-check evidence only; never blindly promoted to verified facts.
- Roofline estimation NEVER guesses chip model: requires explicit chip name (e.g. 910B3),
  applies only to unambiguous standard GEMM/MatMul shapes, and labels all numbers as
  nominal datasheet reference estimates (not measured HBM/L2 hardware byte counters).
"""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any
import xml.etree.ElementTree as ET
import zipfile

from .engine import EngineError, _check_path

# Nominal Ascend chip reference specs (FP16 TFLOPS, INT8 TOPS, HBM bandwidth GB/s).
# Provided strictly as explicit opt-in reference presets, not measured effective peaks.
CHIP_PRESETS: dict[str, dict[str, Any]] = {
    "910B1": {"fp16_tflops": 376.0, "int8_tops": 752.0, "hbm_bw_gbs": 1600.0, "note": "Ascend 910B1 nominal reference"},
    "910B2": {"fp16_tflops": 353.0, "int8_tops": 706.0, "hbm_bw_gbs": 1600.0, "note": "Ascend 910B2 nominal reference"},
    "910B3": {"fp16_tflops": 313.0, "int8_tops": 626.0, "hbm_bw_gbs": 1600.0, "note": "Ascend 910B3 nominal reference"},
    "910B4": {"fp16_tflops": 280.0, "int8_tops": 560.0, "hbm_bw_gbs": 1200.0, "note": "Ascend 910B4 nominal reference"},
    "910B4-1": {"fp16_tflops": 280.0, "int8_tops": 560.0, "hbm_bw_gbs": 1200.0, "note": "Ascend 910B4-1 nominal reference"},
    "310P3": {"fp16_tflops": 70.0, "int8_tops": 140.0, "hbm_bw_gbs": 204.0, "note": "Ascend 310P3 nominal reference"},
}

_DTYPE_BYTES = {
    "fp32": 4, "float32": 4, "float": 4,
    "fp16": 2, "float16": 2, "bf16": 2, "bfloat16": 2,
    "int8": 1, "uint8": 1, "fp8": 1, "int4": 0.5,
}

_NS_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_NS_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


def _col_index(cell_ref: str) -> int:
    m = re.match(r"^([A-Za-z]+)", cell_ref or "")
    if not m:
        return 0
    idx = 0
    for ch in m.group(1).upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _classify_sheet(name: str) -> str:
    low = name.lower()
    if any(k in low for k in ("problem", "overview", "summary", "问题", "总览")):
        return "overview"
    if "aicpu" in low:
        return "aicpu"
    if "shape" in low or "动态" in low:
        return "dynamic_shape"
    if "block" in low:
        return "block_dim"
    if "fusion" in low or "融合" in low:
        return "fusion"
    if any(k in low for k in ("dispatch", "schedule", "host", "acl", "gc", "调度")):
        return "schedule"
    if any(k in low for k in ("comm", "hccl", "通信")):
        return "communication"
    return "other"


def parse_advisor_xlsx(
    source: dict[str, Any],
    *,
    max_uncompressed_bytes: int = 64 * 1024 * 1024,
    max_entries: int = 500,
    max_rows_per_sheet: int = 5000,
) -> dict[str, Any] | None:
    """Safely parse an mstt_advisor_*.xlsx workbook using pure Python stdlib."""
    path = _check_path(source["path"])
    if not zipfile.is_zipfile(path):
        return None
    try:
        with zipfile.ZipFile(path, "r") as zf:
            infos = zf.infolist()
            if len(infos) > max_entries:
                raise EngineError("limit_exceeded", "Advisor xlsx exceeds ZIP entry limit")
            total_uncompressed = sum(i.file_size for i in infos)
            if total_uncompressed > max_uncompressed_bytes:
                raise EngineError("limit_exceeded", "Advisor xlsx exceeds uncompressed size budget")

            names = set(zf.namelist())
            if "xl/workbook.xml" not in names:
                return None

            # Shared strings table
            shared: list[str] = []
            if "xl/sharedStrings.xml" in names:
                ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                for si in ss_root.findall(f"{_NS_MAIN}si"):
                    parts = [t.text or "" for t in si.iter(f"{_NS_MAIN}t")]
                    shared.append("".join(parts))

            # Workbook relationships: rId -> target path
            rels: dict[str, str] = {}
            if "xl/_rels/workbook.xml.rels" in names:
                rel_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
                for rel in rel_root:
                    rid = rel.attrib.get("Id")
                    target = rel.attrib.get("Target", "").lstrip("/")
                    if rid and target:
                        if not target.startswith("xl/"):
                            target = "xl/" + target
                        rels[rid] = target

            wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
            sheets_out = []
            for sheet_el in wb_root.findall(f".//{_NS_MAIN}sheet"):
                sname = sheet_el.attrib.get("name", "Sheet")
                rid = sheet_el.attrib.get(f"{_NS_REL}id")
                target = rels.get(rid or "")
                if not target or target not in names:
                    continue
                ws_root = ET.fromstring(zf.read(target))
                headers: list[str] = []
                sample_rows: list[dict[str, str]] = []
                row_count = 0
                for row_el in ws_root.findall(f".//{_NS_MAIN}sheetData/{_NS_MAIN}row"):
                    cells: dict[int, str] = {}
                    for c_el in row_el.findall(f"{_NS_MAIN}c"):
                        col_i = _col_index(c_el.attrib.get("r", ""))
                        ctype = c_el.attrib.get("t", "")
                        val = ""
                        if ctype == "s":
                            v_el = c_el.find(f"{_NS_MAIN}v")
                            if v_el is not None and v_el.text and v_el.text.isdigit():
                                idx = int(v_el.text)
                                val = shared[idx] if 0 <= idx < len(shared) else ""
                        elif ctype == "inlineStr":
                            val = "".join(t.text or "" for t in c_el.iter(f"{_NS_MAIN}t"))
                        else:
                            v_el = c_el.find(f"{_NS_MAIN}v")
                            val = "" if (v_el is None or v_el.text is None) else v_el.text
                        cells[col_i] = val.strip()
                    if not cells or all(v == "" for v in cells.values()):
                        continue
                    max_c = max(cells)
                    ordered = [cells.get(i, "") for i in range(max_c + 1)]
                    if not headers:
                        headers = ordered
                        continue
                    row_count += 1
                    if row_count > max_rows_per_sheet:
                        break
                    if len(sample_rows) < 10:
                        sample_rows.append({
                            (headers[i] if i < len(headers) and headers[i] else f"col_{i}"): ordered[i][:300]
                            for i in range(min(len(ordered), 12))
                            if ordered[i] != ""
                        })
                sheets_out.append({
                    "sheet_name": sname,
                    "category": _classify_sheet(sname),
                    "columns": headers[:20],
                    "row_count": row_count,
                    "sample_rows": sample_rows,
                })
            return {
                "source_id": source["source_id"],
                "relative_locator": source["relative_locator"],
                "rank_key": source["rank_key"],
                "sheet_count": len(sheets_out),
                "sheets": sheets_out,
                "note": "Cross-check evidence from existing mstt_advisor workbook; verify against primary observed durations.",
            }
    except (zipfile.BadZipFile, ET.ParseError, OSError):
        return None


def _parse_gemm_mnk(shape: str) -> tuple[int, int, int] | None:
    """Parse standard 2D GEMM shape like '\"128,4096;4096,10240;...\"' -> (M, K, N)."""
    if not shape or shape in ("unknown", "N/A"):
        return None
    parts = [p.strip() for p in shape.strip().strip('"').split(";") if p.strip()]
    if len(parts) < 2:
        return None
    try:
        a = [int(x) for x in parts[0].split(",") if x.strip()]
        b = [int(x) for x in parts[1].split(",") if x.strip()]
    except ValueError:
        return None
    if len(a) == 2 and len(b) == 2:
        m, k = a
        if b[0] == k:
            return m, k, b[1]
        if b[1] == k:
            return m, k, b[0]  # transposed B weight (N, K)
    return None


def _parse_dtype_bytes(dtype: str) -> tuple[str, float, float] | None:
    """Return (compute_precision, in_bytes, weight_bytes) from dtype string like 'INT8;INT8' or 'FLOAT16;FLOAT16'."""
    if not dtype or dtype in ("unknown", "N/A"):
        return None
    parts = [p.strip().lower() for p in dtype.split(";") if p.strip()]
    if not parts:
        return None
    b0 = _DTYPE_BYTES.get(parts[0])
    b1 = _DTYPE_BYTES.get(parts[1]) if len(parts) > 1 else b0
    if b0 is None or b1 is None:
        return None
    prec = "int8" if (b0 <= 1 and b1 <= 1) else "fp16"
    return prec, float(b0), float(b1)


def compute_roofline(hotspots: list[dict[str, Any]], chip_name: str | None = None) -> dict[str, Any]:
    """Compute opt-in nominal Roofline reference positions for standard GEMM/MatMul hotspots."""
    if not chip_name:
        return {
            "status": "chip_not_specified",
            "supported_chips": sorted(CHIP_PRESETS),
            "items": [],
            "note": "No chip model specified; pass chip (e.g. 910B3) to enable nominal Roofline reference.",
        }
    key = chip_name.strip().upper()
    if key not in CHIP_PRESETS:
        return {
            "status": "unsupported_chip",
            "requested_chip": chip_name,
            "supported_chips": sorted(CHIP_PRESETS),
            "items": [],
            "note": f"Unknown chip preset '{chip_name}'; nominal Roofline reference skipped.",
        }
    preset = CHIP_PRESETS[key]
    hbm_bw = preset["hbm_bw_gbs"]
    items = []
    seen = set()
    for h in hotspots:
        if h.get("kind") != "compute":
            continue
        name = str(h.get("name", ""))
        shape = str(h.get("shape", ""))
        dtype = str(h.get("dtype", ""))
        sig = (name, shape, dtype)
        if sig in seen:
            continue
        seen.add(sig)
        lname = name.lower()
        is_gemm = any(k in lname for k in ("matmul", "gemm")) and "group" not in lname
        mnk = _parse_gemm_mnk(shape) if is_gemm else None
        dt = _parse_dtype_bytes(dtype) if mnk else None
        pmu = h.get("pmu_avg") or {}
        if not mnk or not dt:
            items.append({
                "name": name, "shape": shape[:60], "dtype": dtype[:40],
                "duration_ms": round(int(h.get("duration_ns") or 0) / 1e6, 3),
                "roofline_status": "unsupported_fused_or_ambiguous_shape",
                "pmu_hint": {k: pmu[k] for k in ("aic_mac_ratio", "aic_mte2_ratio", "cube_utilization") if k in pmu},
            })
            continue
        m, k, n = mnk
        prec, in_b, w_b = dt
        out_b = 2.0  # FP16/BF16 output typical
        flops = 2.0 * m * n * k
        min_bytes = m * k * in_b + k * n * w_b + m * n * out_b
        ai = flops / max(min_bytes, 1.0)
        peak_tops = preset["int8_tops"] if prec == "int8" else preset["fp16_tflops"]
        ridge = (peak_tops * 1e12) / (hbm_bw * 1e9)  # ops / byte
        cnt = max(int(h.get("count") or 1), 1)
        avg_s = (int(h.get("duration_ns") or 0) / cnt) / 1e9
        achieved_tops = (flops / avg_s) / 1e12 if avg_s > 0 else None
        achieved_bw_gbs = (min_bytes / avg_s) / 1e9 if avg_s > 0 else None
        side = "memory_side_nominal" if ai < ridge else "compute_side_nominal"
        peak_pct = round(achieved_tops * 100.0 / peak_tops, 2) if achieved_tops is not None else None
        bw_pct = round(achieved_bw_gbs * 100.0 / hbm_bw, 2) if achieved_bw_gbs is not None else None
        items.append({
            "name": name, "shape": f"{m}x{k}x{n}", "precision": prec.upper(),
            "duration_ms": round(int(h.get("duration_ns") or 0) / 1e6, 3),
            "roofline_status": "nominal_reference",
            "arithmetic_intensity_ops_per_byte": round(ai, 2),
            "chip_ridge_point": round(ridge, 2),
            "roofline_side": side,
            "achieved_tops": None if achieved_tops is None else round(achieved_tops, 2),
            "nominal_peak_pct": peak_pct,
            "achieved_min_bw_gbs": None if achieved_bw_gbs is None else round(achieved_bw_gbs, 2),
            "nominal_hbm_bw_pct": bw_pct,
            "pmu_hint": {k: pmu[k] for k in ("aic_mac_ratio", "aic_mte2_ratio", "cube_utilization") if k in pmu},
        })
        if len(items) >= 15:
            break

    return {
        "status": "ok",
        "chip": key,
        "preset": preset,
        "items": items,
        "note": "Nominal Roofline reference using theoretical minimum bytes (2MNK / min_bytes) and datasheet peaks; not measured HBM/L2 byte counters.",
    }
