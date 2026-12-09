"""Self-contained CPU tests for stream patterns, segmentation, advisor .xlsx, Roofline, and multi-stream DAG."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile

from ascend_rsi.advisor_roofline import compute_roofline, parse_advisor_xlsx
from ascend_rsi.dag import analyze_dag_events, analyze_dag_sqlite
from ascend_rsi.engine import EngineError, collect
from ascend_rsi.patterns import scan_compute_diagnostics, scan_stream_patterns, segment_timeline

ROOT = Path(__file__).resolve().parents[1]


def _make_minimal_xlsx(path: Path, sheets: dict[str, list[list[str]]]):
    """Build a valid OOXML .xlsx workbook using only stdlib zipfile."""
    strings: list[str] = []
    str_idx: dict[str, int] = {}

    def intern(text: str) -> int:
        if text not in str_idx:
            str_idx[text] = len(strings)
            strings.append(text)
        return str_idx[text]

    def col_letter(i: int) -> str:
        res = ""
        n = i + 1
        while n:
            n, rem = divmod(n - 1, 26)
            res = chr(ord("A") + rem) + res
        return res

    sheet_entries = []
    rels_xml = ['<?xml version="1.0" encoding="UTF-8"?>',
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">']
    wb_sheets = []
    for idx, (sname, rows) in enumerate(sheets.items(), 1):
        rid = f"rId{idx}"
        target = f"worksheets/sheet{idx}.xml"
        wb_sheets.append(f'<sheet name="{sname}" sheetId="{idx}" r:id="{rid}"/>')
        rels_xml.append(f'<Relationship Id="{rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="{target}"/>')
        row_xml = []
        for r_i, row in enumerate(rows, 1):
            cells = []
            for c_i, val in enumerate(row):
                ref = f"{col_letter(c_i)}{r_i}"
                si = intern(str(val))
                cells.append(f'<c r="{ref}" t="s"><v>{si}</v></c>')
            row_xml.append(f'<row r="{r_i}">{"".join(cells)}</row>')
        ws = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetData>{"".join(row_xml)}</sheetData></worksheet>'
        )
        sheet_entries.append((f"xl/{target}", ws))
    rels_xml.append("</Relationships>")
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets>{"".join(wb_sheets)}</sheets></workbook>'
    )
    ss_items = "".join(f"<si><t>{s}</t></si>" for s in strings)
    ss_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="{len(strings)}" uniqueCount="{len(strings)}">{ss_items}</sst>'
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", "\n".join(rels_xml))
        zf.writestr("xl/sharedStrings.xml", ss_xml)
        for member, content in sheet_entries:
            zf.writestr(member, content)


class AdvancedCapabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, *args):
        return subprocess.run(
            [sys.executable, str(ROOT / "shared/scripts/analyze.py"), *map(str, args)],
            capture_output=True, text=True, encoding="utf-8",
        )

    def test_stream_patterns_never_cross_streams_and_detect_chains_bursts(self):
        events = [
            # Stream 0: Cast -> tiny Add -> Cast (conversion chain) + 4 tiny kernels (burst)
            {"rank_key": "n:0", "stream_id": "0", "activity": "device", "kind": "compute", "name": "Cast", "start_ns": 0, "end_ns": 10_000},
            {"rank_key": "n:0", "stream_id": "0", "activity": "device", "kind": "compute", "name": "Add", "start_ns": 15_000, "end_ns": 25_000},
            {"rank_key": "n:0", "stream_id": "0", "activity": "device", "kind": "compute", "name": "Cast", "start_ns": 30_000, "end_ns": 40_000},
            {"rank_key": "n:0", "stream_id": "0", "activity": "device", "kind": "compute", "name": "Mul", "start_ns": 45_000, "end_ns": 55_000},
            # Stream 1: single Cast at same timestamp must NOT merge with stream 0
            {"rank_key": "n:0", "stream_id": "1", "activity": "device", "kind": "compute", "name": "Cast", "start_ns": 12_000, "end_ns": 20_000},
        ]
        res = scan_stream_patterns(events)
        r0 = res["by_rank"]["n:0"]
        self.assertEqual(r0["conversion_chain_count"], 1)
        self.assertEqual(r0["top_conversion_chains"][0]["stream_id"], "0")
        self.assertEqual(r0["top_conversion_chains"][0]["length"], 3)
        self.assertEqual(r0["small_burst_count"], 1)
        self.assertEqual(r0["max_burst_length"], 4)

    def test_timeline_segmentation_heuristic_transitions(self):
        events = [
            {"rank_key": "n:0", "stream_id": "0", "activity": "device", "kind": "compute", "name": "PromptFlashAttention", "shape": '"1024,1280"', "start_ns": 0, "end_ns": 500_000},
            {"rank_key": "n:0", "stream_id": "0", "activity": "device", "kind": "compute", "name": "PromptFlashAttention", "shape": '"1024,1280"', "start_ns": 600_000, "end_ns": 1_000_000},
            {"rank_key": "n:0", "stream_id": "0", "activity": "device", "kind": "compute", "name": "IncreFlashAttention", "shape": '"1,1280"', "start_ns": 1_200_000, "end_ns": 1_300_000},
        ]
        seg = segment_timeline(events)
        self.assertEqual(seg["method"], "heuristic_regime_transitions")
        self.assertEqual([s["regime"] for s in seg["candidate_segments"]], ["chunked_prefill_likely", "decode_likely"])
        self.assertFalse(seg["verified"])

    def test_advisor_xlsx_stdlib_parser_and_zip_guard(self):
        xlsx = self.root / "mstt_advisor_20251105.xlsx"
        _make_minimal_xlsx(xlsx, {
            "Problems": [["Category", "Description", "Suggestion"], ["AICPU", "High AICPU ratio", "Move op to AI Core"]],
            "AICPU_Operators": [["Op Name", "Duration(us)"], ["NonZero", "1250.5"]],
        })
        src = {"path": str(xlsx), "source_id": "s1", "relative_locator": xlsx.name, "rank_key": "n:0"}
        adv = parse_advisor_xlsx(src)
        self.assertIsNotNone(adv)
        self.assertEqual(adv["sheet_count"], 2)
        self.assertEqual(adv["sheets"][0]["category"], "overview")
        self.assertEqual(adv["sheets"][0]["sample_rows"][0]["Category"], "AICPU")
        self.assertEqual(adv["sheets"][1]["category"], "aicpu")
        # ZIP-bomb uncompressed budget guard
        with self.assertRaises(EngineError) as caught:
            parse_advisor_xlsx(src, max_uncompressed_bytes=64)
        self.assertEqual(caught.exception.code, "limit_exceeded")

        # End-to-end discovery through collect()
        (self.root / "kernel_details.csv").write_text("Step Id,Name,Accelerator Core,Start Time(us),Duration(us)\n1,MatMul,AI_CORE,10,5\n", encoding="utf-8")
        bundle = collect([str(self.root)])
        self.assertTrue(bundle["capabilities"]["advisor"])
        self.assertEqual(bundle["ancillary"]["advisor"][0]["sheet_count"], 2)

    def test_roofline_opt_in_and_honest_fused_boundary(self):
        hotspots = [
            {"kind": "compute", "name": "MatMulV2", "shape": '"128,4096;4096,4096"', "dtype": "FLOAT16;FLOAT16", "count": 10, "duration_ns": 1_000_000},
            {"kind": "compute", "name": "GroupQuantGemmActivation", "shape": '"1024,6,4096;16,2560,4096"', "dtype": "INT8;INT8", "count": 10, "duration_ns": 2_000_000},
        ]
        # Never guesses chip when omitted
        none_rf = compute_roofline(hotspots, chip_name=None)
        self.assertEqual(none_rf["status"], "chip_not_specified")
        # Explicit 910B3
        rf = compute_roofline(hotspots, chip_name="910B3")
        self.assertEqual(rf["status"], "ok")
        mm = next(i for i in rf["items"] if i["name"] == "MatMulV2")
        self.assertEqual(mm["roofline_status"], "nominal_reference")
        self.assertEqual(mm["roofline_side"], "memory_side_nominal")  # AI ~120 < ridge ~195.6
        grp = next(i for i in rf["items"] if i["name"] == "GroupQuantGemmActivation")
        self.assertEqual(grp["roofline_status"], "unsupported_fused_or_ambiguous_shape")

    def test_sqlite_multistream_dag_monotonic_replay_and_critical_path(self):
        db = self.root / "dag.db"
        with closing(sqlite3.connect(db)) as con:
            con.execute("CREATE TABLE STRING_IDS(id INTEGER, value TEXT)")
            con.executemany("INSERT INTO STRING_IDS VALUES(?,?)", [
                (1, "MatMul"), (2, "Event_Record"), (3, "Event_Wait"), (4, "hcom_allReduce"),
            ])
            con.execute("CREATE TABLE COMPUTE_TASK_INFO(globalTaskId INTEGER, name INTEGER)")
            con.executemany("INSERT INTO COMPUTE_TASK_INFO VALUES(?,?)", [(1, 1), (2, 2), (3, 3), (4, 4)])
            con.execute("CREATE TABLE TASK(startNs INTEGER, endNs INTEGER, streamId INTEGER, globalTaskId INTEGER, taskType INTEGER, eventId INTEGER)")
            con.executemany("INSERT INTO TASK VALUES(?,?,?,?,?,?)", [
                # Stream 0: MatMul (5ms) -> RecordEvent(id=99)
                (0, 5_000_000, 0, 1, 1, None),
                (5_000_000, 5_100_000, 0, 2, 2, 99),
                # Stream 1: WaitEvent(id=99) -> hcom_allReduce (10ms)
                (5_200_000, 5_300_000, 1, 3, 3, 99),
                (5_300_000, 15_300_000, 1, 4, 4, None),
                # Replay 2 of globalTaskId=1 (ACLGraph replay!)
                (16_000_000, 21_000_000, 0, 1, 1, None),
            ])
            con.commit()
        dg = analyze_dag_sqlite(db, rank_key="n:0", window_id="w", start_ns=0, end_ns=25_000_000)
        self.assertEqual(dg["stream_count"], 2)
        self.assertEqual(dg["explicit_cross_stream_edges"], 1)
        self.assertTrue(dg["aclgraph_replay"]["replay_detected"])
        # Critical path goes Stream 0 MatMul (5ms) -> Record (0.1ms) -> cross-edge -> Stream 1 Wait (0.1ms) -> AllReduce (10ms) = 15.2ms exec;
        # Stream 0 wall span including the 10.9ms gap to replay 2 is 21.0ms; FIFO-only exec is 10.1ms so cross-edge delta is 5.1ms.
        self.assertEqual(dg["critical_path"]["cross_stream_hops"], 1)
        self.assertAlmostEqual(dg["critical_path"]["exec_duration_ms"], 15.2, places=2)
        self.assertAlmostEqual(dg["critical_path"]["wall_duration_ms"], 21.0, places=2)
        self.assertAlmostEqual(dg["critical_path"]["cross_stream_exec_delta_ms"], 5.1, places=2)

    def test_advisor_top_findings_batched_gemm_mfu_and_compute_diagnostics(self):
        xlsx = self.root / "mstt_advisor_test.xlsx"
        _make_minimal_xlsx(xlsx, {
            "AICPU Issues": [
                ["Problem", "Duration(us)", "Suggestion"],
                ["NonZero", "4500", "Avoid NonZero"],
                ["Unique", "500", "Avoid Unique"],
            ],
        })
        adv = parse_advisor_xlsx({"path": str(xlsx), "source_id": "s1", "relative_locator": "mstt_advisor_test.xlsx", "rank_key": "n:0"})
        self.assertIsNotNone(adv)
        self.assertEqual(adv["top_findings"][0]["title"], "NonZero")
        self.assertAlmostEqual(adv["top_findings"][0]["time_impact_ms"], 4.5, places=2)
        self.assertEqual(adv["top_findings"][0]["suggestion"], "Avoid NonZero")

        rf = compute_roofline([
            {"kind": "compute", "name": "BatchMatMul", "shape": '"4,32,2048;4,2048,4096"', "dtype": "FLOAT16;FLOAT16;FLOAT16", "count": 2, "duration_ns": 2_000_000},
        ], chip_name="910B3")
        self.assertEqual(rf["status"], "ok")
        self.assertEqual(rf["items"][0]["roofline_status"], "nominal_reference")
        self.assertEqual(rf["items"][0]["shape"], "128x2048x4096")
        self.assertIsNotNone(rf["aggregate_gemm_mfu_pct"])

        diag = scan_compute_diagnostics([
            {"rank_key": "n:0", "activity": "device", "kind": "compute", "name": "NonZero", "start_ns": 0, "end_ns": 500_000, "dtype": "FLOAT64", "shape": '"4"', "pmu": {"core": "AI_CPU"}},
            {"rank_key": "n:0", "activity": "device", "kind": "compute", "name": "hcom_sched", "start_ns": 500_000, "end_ns": 600_000, "dtype": "INT64", "shape": '"1"', "pmu": {"core": "AI_CPU"}},
            {"rank_key": "n:0", "activity": "device", "kind": "compute", "name": "MatMul", "start_ns": 600_000, "end_ns": 700_000, "dtype": "FLOAT16", "shape": '"1,64"', "pmu": {"core": "AI_CORE", "block_dim": 4, "aic_mte2_ratio": 0.85, "aic_mac_ratio": 0.15}},
            {"rank_key": "n:0", "activity": "device", "kind": "compute", "name": "MatMul", "start_ns": 700_000, "end_ns": 800_000, "dtype": "FLOAT16", "shape": '"2,64"', "pmu": {"core": "AI_CORE"}},
            {"rank_key": "n:0", "activity": "device", "kind": "compute", "name": "MatMul", "start_ns": 800_000, "end_ns": 900_000, "dtype": "FLOAT16", "shape": '"4,64"', "pmu": {"core": "AI_CORE"}},
            {"rank_key": "n:0", "activity": "device", "kind": "compute", "name": "MatMul", "start_ns": 900_000, "end_ns": 1_000_000, "dtype": "FLOAT16", "shape": '"8,64"', "pmu": {"core": "AI_CORE"}},
        ])
        d0 = diag["by_rank"]["n:0"]
        self.assertEqual(d0["aicpu_fallbacks"][0]["name"], "NonZero")
        self.assertEqual(d0["hccl_schedule_aicpu_count"], 1)
        self.assertEqual(d0["double_dtype_fallbacks"][0]["name"], "NonZero")
        self.assertEqual(d0["dynamic_shape_candidates"][0]["distinct_shapes"], 4)
        self.assertEqual(d0["low_block_dim_ops"][0]["min_block_dim"], 4)
        self.assertEqual(d0["mte2_bound_hints"][0]["name"], "MatMul")

        # Heuristic text DAG replay motifs
        evs = []
        for i in range(3):
            base = i * 300_000
            evs.extend([
                {"activity": "device", "kind": "compute", "stream_id": "0", "name": "Norm", "start_ns": base, "end_ns": base + 50_000},
                {"activity": "device", "kind": "compute", "stream_id": "0", "name": "MatMul", "start_ns": base + 50_000, "end_ns": base + 150_000},
                {"activity": "device", "kind": "compute", "stream_id": "0", "name": "Add", "start_ns": base + 150_000, "end_ns": base + 200_000},
            ])
        ev_dag = analyze_dag_events(evs, trace_path=None, rank_key="n:0", window_id="w", start_ns=0, end_ns=1_000_000)
        self.assertFalse(ev_dag["aclgraph_replay"]["replay_detected"])
        self.assertTrue(ev_dag["aclgraph_replay"]["heuristic_replay_suspected"])
        self.assertEqual(ev_dag["aclgraph_replay"]["max_repeated_3op_motif"], 3)

    def test_cli_chip_roofline_and_dag_end_to_end(self):
        src = self.root / "input"; src.mkdir()
        (src / "kernel_details.csv").write_text(
            "Step Id,Name,Accelerator Core,Stream ID,Start Time(us),Duration(us),Input Shapes,Input Data Types\n"
            '1,MatMulV2,AI_CORE,0,1000,100,"128,4096;4096,4096",FLOAT16;FLOAT16\n'
            '1,Cast,AI_VECTOR_CORE,0,1110,10,"128,4096",FLOAT16\n'
            '1,Cast,AI_VECTOR_CORE,0,1125,10,"128,4096",FLOAT32\n'
            '1,Cast,AI_VECTOR_CORE,0,1140,10,"128,4096",FLOAT16\n',
            encoding="utf-8",
        )
        run = self.root / "run"
        req = self.root / "req.json"
        req.write_text(json.dumps({
            "input_roots": [str(src)], "output_root": str(run),
            "goal": "compute", "window_selection": {"kind": "steps", "steps": ["1"]},
        }), encoding="utf-8")
        self.assertEqual(self.call("prepare", "--request", req, "--chip", "910B3").returncode, 0)
        rd = self.call("dag", "--run-dir", run)
        self.assertEqual(rd.returncode, 0, rd.stderr)
        self.assertEqual(self.call("topic", "--run-dir", run, "--name", "compute").returncode, 0)
        self.assertEqual(self.call("finalize", "--run-dir", run).returncode, 0)
        summ = (run / "summary.md").read_text(encoding="utf-8")
        self.assertIn("910B3", summ)
        self.assertIn("同流算子序列", summ)
        self.assertIn("多流 Event DAG", summ)
        # Finalized run rejects in-place dag, accepts --output
        self.assertNotEqual(self.call("dag", "--run-dir", run).returncode, 0)
        ext = self.root / "dag_ext.json"
        self.assertEqual(self.call("dag", "--run-dir", run, "--output", ext).returncode, 0)
        self.assertTrue(ext.exists())

    def test_roofline_custom_chip_grouped_gemm_attention_and_compute_supported(self):
        hotspots = [
            {"kind": "compute", "name": "MatMulV2", "shape": '"128,4096;4096,4096"', "dtype": "FLOAT16;FLOAT16", "count": 4, "duration_ns": 1_000_000},
            {"kind": "compute", "name": "GroupedMatmul", "shape": '"4,8,1024;4,1024,2048"', "dtype": "FLOAT16;FLOAT16;FLOAT16", "count": 4, "duration_ns": 1_000_000},
            {"kind": "compute", "name": "FlashAttentionScore", "shape": '"2,1024,16,128;2,1024,16,128;2,1024,16,128"', "dtype": "FLOAT16;FLOAT16;FLOAT16", "count": 2, "duration_ns": 2_000_000},
        ]
        rf_910b2c = compute_roofline(hotspots, chip_name="910B2C")
        self.assertEqual(rf_910b2c["status"], "ok")
        self.assertEqual(rf_910b2c["chip"], "910B2C")

        rf = compute_roofline(hotspots, chip_name="CUSTOM:752:3200:1504")
        self.assertEqual(rf["status"], "ok")
        self.assertEqual(rf["chip"], "CUSTOM:752:3200:1504")
        gmm = next(i for i in rf["items"] if i["name"] == "GroupedMatmul")
        self.assertEqual(gmm["roofline_status"], "nominal_reference")
        self.assertEqual(gmm["op_class"], "grouped_gemm")
        attn = next(i for i in rf["items"] if i["name"] == "FlashAttentionScore")
        self.assertEqual(attn["roofline_status"], "nominal_reference")
        self.assertEqual(attn["op_class"], "attention")
        self.assertIsNotNone(rf["aggregate_gemm_mfu_pct"])
        self.assertIsNotNone(rf["aggregate_compute_mfu_pct"])

        # End-to-end compute topic supported Finding (kernel AICPU fallback + Advisor AICPU Issues)
        src = self.root / "src_comp_sup"
        src.mkdir()
        (src / "kernel_details.csv").write_text(
            "Step Id,Name,Type,Accelerator Core,Start Time(us),Duration(us),Input Shapes,Input Data Types,aic_mte2_ratio,Block Dim\n"
            '1,MatMulV2,MatMul,AI_CORE,100,1000,"128,4096;4096,4096","FLOAT16;FLOAT16",0.1,32\n'
            '1,FlashAttentionScore,FlashAttentionScore,AI_CORE,1200,2000,"2,1024,16,128;2,1024,16,128;2,1024,16,128","FLOAT16;FLOAT16;FLOAT16",0.2,32\n'
            '1,NonZero,NonZero,AI_CPU,3500,5000,"128","INT64",0.0,1\n',
            encoding="utf-8",
        )
        _make_minimal_xlsx(src / "mstt_advisor_comp.xlsx", {
            "AICPU Issues": [["Problem", "Duration(us)", "Suggestion"], ["NonZero", "5000", "Avoid NonZero"]],
        })
        run = self.root / "run_comp_sup"
        req = self.root / "req_comp_sup.json"
        req.write_text(json.dumps({
            "input_roots": [str(src)], "output_root": str(run),
            "goal": "compute", "window_selection": {"kind": "steps", "steps": ["1"]},
        }), encoding="utf-8")
        self.assertEqual(self.call("prepare", "--request", req, "--chip", "CUSTOM:752:3200").returncode, 0)
        self.assertEqual(self.call("topic", "--run-dir", run, "--name", "compute").returncode, 0)
        tcomp = json.loads((run / "topics" / "compute.json").read_text(encoding="utf-8"))
        aicpu_findings = [f for f in tcomp["findings"] if f["claim_code"] == "AICPU_COMPUTE_FALLBACK"]
        self.assertTrue(aicpu_findings)
        self.assertEqual(aicpu_findings[0]["verification_state"], "supported")
        self.assertGreaterEqual(len(aicpu_findings[0]["supporting_evidence"]), 2)
        self.assertEqual(self.call("finalize", "--run-dir", run).returncode, 0)
        summ = (run / "summary.md").read_text(encoding="utf-8")
        self.assertIn("匹配计算算子聚合 MFU", summ)
        self.assertIn("attention", summ)

    def test_schedule_topic_integrates_dag_and_breakdown(self):
        db = self.root / "sched_dag.db"
        with closing(sqlite3.connect(db)) as con:
            con.execute("CREATE TABLE STRING_IDS(id INTEGER, value TEXT)")
            con.executemany("INSERT INTO STRING_IDS VALUES(?,?)", [
                (1, "MatMul"), (2, "Event_Record"), (3, "Event_Wait"), (4, "hcom_allReduce"),
            ])
            con.execute("CREATE TABLE COMPUTE_TASK_INFO(globalTaskId INTEGER, name INTEGER)")
            con.executemany("INSERT INTO COMPUTE_TASK_INFO VALUES(?,?)", [(1, 1), (2, 2), (3, 3), (4, 4)])
            con.execute("CREATE TABLE TASK(startNs INTEGER, endNs INTEGER, streamId INTEGER, globalTaskId INTEGER, taskType INTEGER, eventId INTEGER)")
            con.executemany("INSERT INTO TASK VALUES(?,?,?,?,?,?)", [
                (0, 5_000_000, 0, 1, 1, None),
                (5_000_000, 5_100_000, 0, 2, 2, 99),
                (5_200_000, 5_300_000, 1, 3, 3, 99),
                (5_300_000, 15_300_000, 1, 4, 4, None),
                (16_000_000, 21_000_000, 0, 1, 1, None),
            ])
            con.commit()
        run = self.root / "run_sched_dag"
        req = self.root / "req_sched_dag.json"
        req.write_text(json.dumps({
            "input_roots": [str(db)], "output_root": str(run),
            "goal": "schedule", "window_selection": {"kind": "full_range", "confirmation": "explicit"},
        }), encoding="utf-8")
        self.assertEqual(self.call("prepare", "--request", req).returncode, 0)
        self.assertEqual(self.call("dag", "--run-dir", run).returncode, 0)
        self.assertEqual(self.call("topic", "--run-dir", run, "--name", "schedule").returncode, 0)
        tsched = json.loads((run / "topics" / "schedule.json").read_text(encoding="utf-8"))
        sup = {f["claim_code"] for f in tsched["findings"] if f["verification_state"] == "supported"}
        self.assertIn("CROSS_STREAM_SYNC_CRITICAL_PATH", sup)
        self.assertIn("ACLGRAPH_REPLAY_DETECTED", sup)
        self.assertEqual(self.call("finalize", "--run-dir", run).returncode, 0)


if __name__ == "__main__":
    unittest.main()
