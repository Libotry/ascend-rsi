"""Unit and CLI tests for compare, memory, SQLite HCCL/group/cluster, and same-node clock/phase."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from ascend_rsi.clock_phase import analyze_same_node_clocks, infer_phase_hints
from ascend_rsi.engine import collect

ROOT = Path(__file__).resolve().parents[1]


class ExtensionTests(unittest.TestCase):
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

    def test_same_node_clock_alignment_and_cross_node_guard(self):
        infos = [
            {"rank_key": "nodeA:0", "start_info": {"syscnt_enable": True, "freq": 2600},
             "end_info": {"collectionTimeEnd": 1_000_000_000_000, "MonotonicTimeEnd": 500_000_000_000}},
            {"rank_key": "nodeA:1", "start_info": {"syscnt_enable": True, "freq": 2600},
             "end_info": {"collectionTimeEnd": 1_000_000_500_000, "MonotonicTimeEnd": 500_000_400_000}},
        ]
        rows = [
            {"rank_key": "nodeA:0", "available": True, "start_ns": 100_000_000},
            {"rank_key": "nodeA:1", "available": True, "start_ns": 131_720_000},
        ]
        clk = analyze_same_node_clocks(infos, rows)
        self.assertEqual(clk["clock_alignment_scope"], "same_node_verified")
        self.assertFalse(clk["cross_node_aligned"])
        self.assertEqual(clk["nodes"][0]["earliest_rank"], "nodeA:0")
        self.assertEqual(clk["nodes"][0]["latest_rank"], "nodeA:1")
        self.assertAlmostEqual(clk["nodes"][0]["max_start_skew_ms"], 31.72, places=2)

        # Adding a second node must keep cross_node_aligned=False
        infos2 = infos + [
            {"rank_key": "nodeB:2", "start_info": {"syscnt_enable": True, "freq": 2600},
             "end_info": {"collectionTimeEnd": 1_000_000_000_000, "MonotonicTimeEnd": 500_000_000_000}},
            {"rank_key": "nodeB:3", "start_info": {"syscnt_enable": True, "freq": 2600},
             "end_info": {"collectionTimeEnd": 1_000_000_000_000, "MonotonicTimeEnd": 500_000_000_000}},
        ]
        clk2 = analyze_same_node_clocks(infos2, rows)
        self.assertEqual(clk2["clock_alignment_scope"], "same_node_only_cross_node_unaligned")
        self.assertFalse(clk2["cross_node_aligned"])

    def test_phase_hints_conservative(self):
        pref = infer_phase_hints([{"kind": "compute", "name": "FlashAttentionChunkPaKvSplit", "shape": '"1024,1280"'}])
        self.assertEqual(pref["inferred_phase"], "prefill_or_chunked_prefill_likely")
        self.assertFalse(pref["verified"])
        dec = infer_phase_hints([{"kind": "compute", "name": "IncreFlashAttention", "shape": '"1,1280"'}])
        self.assertEqual(dec["inferred_phase"], "decode_likely")
        self.assertFalse(dec["verified"])

    def test_memory_csv_parsing_and_topic(self):
        pt = self.root / "nodeM_100_20251105_ascend_pt"
        out = pt / "ASCEND_PROFILER_OUTPUT"
        out.mkdir(parents=True)
        (pt / "profiler_info_0.json").write_text('{"rank_id":0,"config":{"common_config":{"profile_memory":true}}}', encoding="utf-8")
        (out / "kernel_details.csv").write_text("Step Id,Name,Accelerator Core,Start Time(us),Duration(us)\n1,MatMul,AI_CORE,100,50\n", encoding="utf-8")
        (out / "memory_record.csv").write_text(
            "Component,Timestamp(us),Total Allocated(MB),Total Reserved(MB),Total Active(MB)\n"
            "PTA,100,10240.0,12288.0,10200.0\n"
            "PTA,150,14336.0,16384.0,14300.0\n", encoding="utf-8"
        )
        (out / "operator_memory.csv").write_text(
            "Name,Size(KB),Allocation Time(us),Release Time(us),Allocation Total Allocated(MB)\n"
            "kv_cache_alloc,2097152,100,,12288.0\n"
            "aten::matmul,524288,120,140,14336.0\n", encoding="utf-8"
        )
        (out / "npu_module_mem.csv").write_text("Component,Total Reserved(MB)\nPTA,16384.0\nHCCL,1024.0\n", encoding="utf-8")
        run = self.root / "run_mem"
        req = self.root / "req_mem.json"
        req.write_text(json.dumps({
            "input_roots": [str(pt)], "output_root": str(run),
            "goal": "memory", "window_selection": {"kind": "steps", "steps": ["1"]},
        }), encoding="utf-8")
        self.assertEqual(self.call("prepare", "--request", req).returncode, 0)
        rc = self.call("topic", "--run-dir", run, "--name", "memory")
        self.assertEqual(rc.returncode, 0, rc.stderr)
        self.assertIn(json.loads(rc.stdout)["topic_status"], ("completed", "limited"))
        self.assertEqual(self.call("finalize", "--run-dir", run).returncode, 0)
        summ = (run / "summary.md").read_text(encoding="utf-8")
        self.assertIn("14336.0 MB", summ)
        self.assertIn("kv_cache_alloc", summ)
        self.assertIn("HCCL=1024.0 MB", summ)

    def test_memory_disabled_is_not_applicable(self):
        pt = self.root / "nodeM_101_20251105_ascend_pt"
        out = pt / "ASCEND_PROFILER_OUTPUT"
        out.mkdir(parents=True)
        (pt / "profiler_info_0.json").write_text('{"rank_id":0,"config":{"common_config":{"profile_memory":false}}}', encoding="utf-8")
        (out / "kernel_details.csv").write_text("Step Id,Name,Accelerator Core,Start Time(us),Duration(us)\n1,MatMul,AI_CORE,100,50\n", encoding="utf-8")
        run = self.root / "run_nomem"
        req = self.root / "req_nomem.json"
        req.write_text(json.dumps({
            "input_roots": [str(pt)], "output_root": str(run),
            "goal": "memory", "window_selection": {"kind": "steps", "steps": ["1"]},
        }), encoding="utf-8")
        self.assertEqual(self.call("prepare", "--request", req).returncode, 0)
        rc = self.call("topic", "--run-dir", run, "--name", "memory")
        self.assertEqual(rc.returncode, 0, rc.stderr)
        self.assertEqual(json.loads(rc.stdout)["topic_status"], "not_applicable")

    def test_sqlite_hccl_group_mapping_and_cluster_output(self):
        pt = self.root / "nodeC_200_20251105_ascend_pt"
        pt.mkdir(parents=True)
        (pt / "profiler_info_0.json").write_text('{"rank_id":0}', encoding="utf-8")
        (pt / "profiler_metadata.json").write_text(json.dumps({
            "parallel_group_info": {"grp_hash_1": {"group_name": "ep", "global_ranks": [0, 1, 2, 3]}}
        }), encoding="utf-8")
        db = pt / "ascend_pytorch_profiler_0.db"
        with closing(sqlite3.connect(db)) as con:
            con.execute("CREATE TABLE STRING_IDS(id INTEGER, value TEXT)")
            con.executemany("INSERT INTO STRING_IDS VALUES(?,?)", [
                (1, "hcom_alltoall__1"), (2, "hcom_alltoall"), (3, "grp_hash_1"),
                (4, "Notify_Wait"), (5, "SDMA_Memcpy"), (6, "HCCS"), (7, "hcom_allReduce__2"),
            ])
            con.execute("CREATE TABLE TASK(startNs INTEGER, endNs INTEGER, streamId INTEGER, globalTaskId INTEGER)")
            con.execute("INSERT INTO TASK VALUES(1000000, 11000000, 1, 1)")
            con.execute("CREATE TABLE COMPUTE_TASK_INFO(globalTaskId INTEGER, name INTEGER, taskType INTEGER, inputShapes INTEGER)")
            con.execute("INSERT INTO COMPUTE_TASK_INFO VALUES(1, 1, 2, 3)")
            con.execute("CREATE TABLE COMMUNICATION_OP(opId INTEGER, opName INTEGER, opType INTEGER, groupName INTEGER, startNs INTEGER, endNs INTEGER)")
            con.executemany("INSERT INTO COMMUNICATION_OP VALUES(?,?,?,?,?,?)", [
                (10, 1, 2, 3, 1000000, 11000000),   # 10ms total: 8ms wait + 2ms transport -> wait-caused
                (11, 7, 2, 3, 12000000, 14000000),  # 2ms total: 0ms wait + 2ms transport -> real-transfer-slow-suspected
            ])
            con.execute("CREATE TABLE COMMUNICATION_TASK_INFO(opId INTEGER, taskType INTEGER, transportType INTEGER, size INTEGER, durationNs INTEGER)")
            con.executemany("INSERT INTO COMMUNICATION_TASK_INFO VALUES(?,?,?,?,?)", [
                (10, 4, 6, 0, 8000000),
                (10, 5, 6, 20000000, 2000000),      # 20 MB / 2ms = 10 GB/s
                (11, 5, 6, 10000000, 2000000),      # 10 MB / 2ms = 5 GB/s
            ])
            con.execute("CREATE TABLE MEMORY_RECORD(totalAllocated INTEGER, totalReserved INTEGER, totalActive INTEGER)")
            con.execute("INSERT INTO MEMORY_RECORD VALUES(104857600, 209715200, 104857600)")
            con.commit()
        # Also drop a cluster_step_trace_time.csv
        (self.root / "cluster_step_trace_time.csv").write_text(
            "Step,Index,Computing,Communication(Not Overlapped),Free\n"
            "4,0,100.0,1900.0,5.0\n4,1,100.0,60.0,1850.0\n", encoding="utf-8"
        )
        bundle = collect([str(self.root)])
        self.assertTrue(bundle["capabilities"]["communication"])
        self.assertTrue(bundle["capabilities"]["group_mapping"])
        self.assertTrue(bundle["capabilities"]["cluster_summary"])
        self.assertTrue(bundle["capabilities"]["memory"])
        hccl = bundle["ancillary"]["sqlite_hccl"][0]
        gates = {inst["op_name"]: inst["wait_gate"] for inst in hccl["top_instances"]}
        self.assertEqual(gates["hcom_alltoall__1"], "wait-caused")
        self.assertEqual(gates["hcom_allReduce__2"], "real-transfer-slow-suspected")
        self.assertEqual(bundle["ancillary"]["group_mapping"][0]["groups"]["grp_hash_1"]["group_name"], "ep")
        self.assertEqual(bundle["ancillary"]["cluster_step_trace"][0]["free_spread"]["max"][0], "1")

    def test_compare_two_runs_and_summary(self):
        def make_run(tag, dur_matmul, dur_cast):
            src = self.root / f"src_{tag}"; src.mkdir()
            (src / "kernel_details.csv").write_text(
                f"Step Id,Name,Accelerator Core,Start Time(us),Duration(us)\n"
                f"1,MatMul,AI_CORE,1000,{dur_matmul}\n"
                f"1,Cast,AI_VECTOR_CORE,5000,{dur_cast}\n", encoding="utf-8"
            )
            run = self.root / f"run_{tag}"
            req = self.root / f"req_{tag}.json"
            req.write_text(json.dumps({
                "input_roots": [str(src)], "output_root": str(run),
                "goal": "overview", "window_selection": {"kind": "steps", "steps": ["1"]},
            }), encoding="utf-8")
            r = self.call("analyze", "--request", req, "--facts-only")
            self.assertEqual(r.returncode, 0, r.stderr)
            return run

        base = make_run("base", 2000, 500)
        cand = make_run("cand", 1000, 800)  # MatMul faster (-1ms), Cast slower (+0.3ms)
        out = self.root / "cmp_out"
        rc = self.call("compare", "--baseline", base, "--candidate", cand, "--output", out)
        self.assertEqual(rc.returncode, 0, rc.stderr)
        res = json.loads((out / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(res["schema_version"], "va-profile-compare/1.0")
        self.assertEqual(res["top_improved_ops"][0]["name"], "MatMul")
        self.assertAlmostEqual(res["top_improved_ops"][0]["delta_ms"], -1.0, places=2)
        self.assertEqual(res["top_regressed_ops"][0]["name"], "Cast")
        self.assertAlmostEqual(res["top_regressed_ops"][0]["delta_ms"], 0.3, places=2)
        self.assertEqual(res["artifacts"]["summary.md"], hashlib.sha256((out / "summary.md").read_bytes()).hexdigest())
        summ = (out / "summary.md").read_text(encoding="utf-8")
        self.assertIn("MatMul", summ)
        self.assertIn("Cast", summ)


if __name__ == "__main__":
    unittest.main()
