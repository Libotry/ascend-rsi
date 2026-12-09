"""Unit and CLI tests for compare, memory, SQLite HCCL/group/cluster, and same-node clock/phase."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest

from ascend_rsi.clock_phase import analyze_same_node_clocks, infer_phase_hints
from ascend_rsi.comm_detail import attribute_cross_rank_stragglers
from ascend_rsi.engine import collect
from ascend_rsi.memory import inspect_safetensors_header, parse_model_config_memory, reconcile_memory_p0_p4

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

    def test_compare_preserves_shape_variants_and_strict_gates(self):
        def make_run(tag, d_big, d_small, sig):
            src = self.root / f"src_var_{tag}"; src.mkdir()
            (src / "kernel_details.csv").write_text(
                "Step Id,Name,Accelerator Core,Start Time(us),Duration(us),Input Shapes,Input Data Types\n"
                f'1,MatMul,AI_CORE,1000,{d_big},"128,4096;4096,4096",FLOAT16;FLOAT16\n'
                f'1,MatMul,AI_CORE,5000,{d_small},"1,4096;4096,4096",FLOAT16;FLOAT16\n',
                encoding="utf-8",
            )
            run = self.root / f"run_var_{tag}"
            req = self.root / f"req_var_{tag}.json"
            req.write_text(json.dumps({
                "input_roots": [str(src)], "output_root": str(run),
                "goal": "overview", "window_selection": {"kind": "steps", "steps": ["1"]},
                "input_signature": sig,
            }), encoding="utf-8")
            r = self.call("analyze", "--request", req, "--facts-only")
            self.assertEqual(r.returncode, 0, r.stderr)
            return run

        base = make_run("b", 2000, 100, "qwen-bs1")
        cand_same = make_run("c1", 1000, 400, "qwen-bs1")
        out_ok = self.root / "cmp_var_ok"
        rc = self.call("compare", "--baseline", base, "--candidate", cand_same, "--output", out_ok, "--strict")
        self.assertEqual(rc.returncode, 0, rc.stderr)
        res = json.loads((out_ok / "result.json").read_text(encoding="utf-8"))
        self.assertTrue(res["comparable"])
        # Same op name MatMul with different shapes must remain separate (one improved, one regressed)
        self.assertEqual(res["top_improved_ops"][0]["shape"], "128,4096;4096,4096")
        self.assertEqual(res["top_regressed_ops"][0]["shape"], "1,4096;4096,4096")

        cand_diff = make_run("c2", 1000, 400, "qwen-bs32")
        out_bad = self.root / "cmp_var_bad"
        rc_bad = self.call("compare", "--baseline", base, "--candidate", cand_diff, "--output", out_bad, "--strict")
        self.assertEqual(rc_bad.returncode, 3)
        res_bad = json.loads((out_bad / "result.json").read_text(encoding="utf-8"))
        self.assertFalse(res_bad["comparable"])
        self.assertIn("input_signature_mismatch", res_bad["incomparable_reasons"])

    def test_cluster_analysis_db_bandwidth_matrix_and_total_filter(self):
        src = self.root / "cluster_bundle"; src.mkdir()
        (src / "kernel_details.csv").write_text(
            "Step Id,Name,Accelerator Core,Start Time(us),Duration(us)\n"
            "1,MatMul,AI_CORE,1000,500\n", encoding="utf-8",
        )
        cdb = src / "cluster_analysis.db"
        with closing(sqlite3.connect(cdb)) as con:
            con.execute("CREATE TABLE CommunicationGroupMapping(group_name TEXT, pg_name TEXT, type TEXT, rank_set TEXT)")
            con.execute("INSERT INTO CommunicationGroupMapping VALUES('grp_tp', 'tp', 'HCCL', '0,1')")
            con.execute("CREATE TABLE ClusterStepTraceTime([Step] TEXT, [Index] TEXT, Computing REAL, [Communication(Not Overlapped)] REAL, Free REAL)")
            con.executemany("INSERT INTO ClusterStepTraceTime VALUES(?,?,?,?,?)", [
                ("1", "0", 120.0, 80.0, 10.0),
                ("1", "1", 122.0, 5.0, 90.0),
            ])
            con.execute("CREATE TABLE ClusterCommunicationBandwidth(hccl_op_name TEXT, group_name TEXT, rank_id INTEGER, step TEXT, band_type TEXT, transit_size REAL, transit_time REAL, bandwidth REAL, large_packet_ratio REAL)")
            con.executemany("INSERT INTO ClusterCommunicationBandwidth VALUES(?,?,?,?,?,?,?,?,?)", [
                ("Total Op Info", "grp_tp", 0, "1", "SDMA", 999.0, 999.0, 1.0, 0.0),  # must be filtered out
                ("allreduce_0", "grp_tp", 0, "1", "SDMA", 10.0, 5.0, 2.0, 0.0),       # small packet, 2 GB/s
                ("allreduce_1", "grp_tp", 0, "1", "SDMA", 90.0, 5.0, 18.0, 1.0),      # 18 GB/s; effective = 100/10 = 10 GB/s, mean = 10 GB/s
            ])
            con.execute("CREATE TABLE ClusterCommunicationMatrix(src_rank INTEGER, dst_rank INTEGER, group_name TEXT, transport_type TEXT, transit_size REAL, transit_time REAL, bandwidth REAL)")
            con.executemany("INSERT INTO ClusterCommunicationMatrix VALUES(?,?,?,?,?,?,?)", [
                (0, 1, "grp_tp", "HCCS", 64.0, 2.0, 32.0),
                (1, 0, "grp_tp", "RDMA", 16.0, 8.0, 2.0),
            ])
            con.commit()
        bundle = collect([str(src)])
        self.assertTrue(bundle["capabilities"]["cluster_summary"])
        cbw = bundle["ancillary"]["cluster_comm_bandwidth"][0]
        self.assertEqual(cbw["filtered_total_rows"], 1)
        sdma = cbw["by_group_transport"][0]
        self.assertAlmostEqual(sdma["effective_bw_gbs"], 10.0, places=2)
        self.assertEqual(sdma["small_packet_rows"], 1)
        mat = bundle["ancillary"]["communication_matrix"][0]
        self.assertEqual(mat["slowest_links"][0]["transport"], "RDMA")

        run = self.root / "run_cluster"
        req = self.root / "req_cluster.json"
        req.write_text(json.dumps({
            "input_roots": [str(src)], "output_root": str(run),
            "goal": "communication", "window_selection": {"kind": "steps", "steps": ["1"]},
        }), encoding="utf-8")
        self.assertEqual(self.call("prepare", "--request", req).returncode, 0)
        self.assertEqual(self.call("topic", "--run-dir", run, "--name", "communication").returncode, 0)
        self.assertEqual(self.call("finalize", "--run-dir", run).returncode, 0)
        summ = (run / "summary.md").read_text(encoding="utf-8")
        self.assertIn("有效吞吐 vs 均值带宽", summ)
        self.assertIn("RDMA=2.0 GB/s", summ)

    def test_msmemscope_csv_and_sqlite_leak_detection(self):
        src = self.root / "memscope_src"
        r0 = src / "rank_0"; r0.mkdir(parents=True)
        r1 = src / "rank_1"; r1.mkdir(parents=True)
        (r0 / "memscope_dump_0.csv").write_text(
            "ID,Event,Name,Timestamp(ns),Process Id,Thread Id,Device Id,Ptr,Attr\n"
            '1,MALLOC,aten::empty,1000,1,1,0,0x100,"{""addr"":""0x100"",""size"":10485760,""used"":10485760,""total"":20971520,""owner"":""kv_cache""}"\n'
            '2,MALLOC,aten::matmul,2000,1,1,0,0x200,"{""addr"":""0x200"",""size"":5242880,""used"":15728640,""total"":20971520,""owner"":""tmp_act""}"\n'
            '3,FREE,aten::matmul,3000,1,1,0,0x200,"{""addr"":""0x200"",""size"":5242880,""used"":10485760,""total"":20971520,""owner"":""tmp_act""}"\n'
            '4,MALLOC,kv_grow,4000,1,1,0,0x300,"{""addr"":""0x300"",""size"":20971520,""used"":31457280,""total"":41943040,""owner"":""kv_cache""}"\n'
            '5,OOM,alloc_fail,5000,1,1,0,0x0,"{""size"":67108864,""owner"":""activation""}"\n',
            encoding="utf-8",
        )
        # Standalone SQLite LEAKS_DUMP database on rank_1
        mdb = r1 / "memscope_dump_leaks.db"
        with closing(sqlite3.connect(mdb)) as con:
            con.execute("CREATE TABLE LEAKS_DUMP(Event TEXT, Name TEXT, Ptr TEXT, Attr TEXT)")
            con.execute('INSERT INTO LEAKS_DUMP VALUES("MALLOC", "leak_op", "0x999", \'{"addr":"0x999","size":4194304,"owner":"weights"}\')')
            con.commit()
        bundle = collect([str(src)])
        self.assertTrue(bundle["capabilities"]["memory"])
        ms_items = bundle["ancillary"]["msmemscope"]
        self.assertEqual(len(ms_items), 2)
        csv_ms = next(x for x in ms_items if x["relative_locator"].endswith(".csv"))
        self.assertEqual(csv_ms["unpaired_malloc_count"], 2)
        self.assertAlmostEqual(csv_ms["unpaired_malloc_mb"], 30.0, places=2)
        self.assertEqual(csv_ms["curve_trend"], "rising_step")
        self.assertEqual(csv_ms["oom_event_count"], 1)
        self.assertEqual(csv_ms["top_unreleased_owners"][0]["owner"], "kv_cache")

    def test_cross_rank_straggler_attribution_and_ep_load_balance(self):
        # 1) Host/dispatch straggler vs waiter
        attr_host = attribute_cross_rank_stragglers([
            {"rank_key": "rank:0", "available": True, "observed_span_ns": 200_000_000, "uncovered_observed_ns": 100_000_000, "exposed_comm_ns": 10_000_000, "compute_union_ns": 90_000_000},
            {"rank_key": "rank:1", "available": True, "observed_span_ns": 200_000_000, "uncovered_observed_ns": 5_000_000, "exposed_comm_ns": 105_000_000, "compute_union_ns": 90_000_000},
        ])
        self.assertEqual(attr_host["classification"], "slow_rank_host_or_dispatch")
        self.assertEqual(attr_host["host_straggler_ranks"], ["rank:0"])
        self.assertEqual(attr_host["waiter_ranks"], ["rank:1"])

        # 2) Compute straggler + EP load balance CV
        attr_comp = attribute_cross_rank_stragglers([
            {"rank_key": "rank:0", "available": True, "observed_span_ns": 200_000_000, "uncovered_observed_ns": 5_000_000, "exposed_comm_ns": 15_000_000, "compute_union_ns": 180_000_000},
            {"rank_key": "rank:1", "available": True, "observed_span_ns": 200_000_000, "uncovered_observed_ns": 5_000_000, "exposed_comm_ns": 135_000_000, "compute_union_ns": 60_000_000},
        ])
        self.assertEqual(attr_comp["classification"], "slow_rank_compute")
        self.assertEqual(attr_comp["compute_straggler_ranks"], ["rank:0"])
        self.assertEqual(attr_comp["ep_load_balance"]["compute_max_min_ratio"], 3.0)
        self.assertGreater(attr_comp["ep_load_balance"]["compute_cv_pct"], 0.0)

        # 3) Slow link suspected + communication topic supported Finding end-to-end
        src = self.root / "comm_supported_src"
        for idx in (0, 1):
            rdir = src / f"rank_{idx}"
            rdir.mkdir(parents=True)
            db = rdir / f"ascend_pytorch_profiler_{idx}.db"
            with closing(sqlite3.connect(db)) as con:
                con.execute("CREATE TABLE STRING_IDS(id INTEGER, value TEXT)")
                con.executemany("INSERT INTO STRING_IDS VALUES(?,?)", [
                    (1, "hcom_allReduce__0"), (2, "hcom_allReduce"), (3, "grp_hash_0"),
                    (4, "Notify_Wait"), (5, "RDMASend"), (6, "RDMA"), (7, "MatMul"), (8, "AI_CORE"),
                ])
                con.execute("CREATE TABLE TASK(startNs INTEGER, endNs INTEGER, streamId INTEGER, globalTaskId INTEGER)")
                con.executemany("INSERT INTO TASK VALUES(?,?,?,?)", [
                    (1_000_000, 51_000_000, 0, 1),
                    (51_000_000, 111_000_000 if idx == 0 else 109_000_000, 1, 2),
                ])
                con.execute("CREATE TABLE COMPUTE_TASK_INFO(globalTaskId INTEGER, name INTEGER, taskType INTEGER, inputShapes INTEGER)")
                con.executemany("INSERT INTO COMPUTE_TASK_INFO VALUES(?,?,?,?)", [
                    (1, 7, 8, 3),
                    (2, 1, 2, 3),
                ])
                con.execute("CREATE TABLE COMMUNICATION_OP(opId INTEGER, opName INTEGER, opType INTEGER, groupName INTEGER, startNs INTEGER, endNs INTEGER)")
                con.execute("INSERT INTO COMMUNICATION_OP VALUES(1, 1, 2, 3, 51000000, 111000000)")
                con.execute("CREATE TABLE COMMUNICATION_TASK_INFO(opId INTEGER, taskType INTEGER, transportType INTEGER, size INTEGER, durationNs INTEGER)")
                con.executemany("INSERT INTO COMMUNICATION_TASK_INFO VALUES(?,?,?,?,?)", [
                    (1, 4, 6, 0, 2_000_000),
                    (1, 5, 6, 10_000_000, 58_000_000),  # 10 MB / 58 ms -> ~0.17 GB/s (slow RDMA < 1.0 GB/s)
                ])
                con.commit()
        cdb = src / "cluster_analysis_output" / "cluster_analysis.db"
        cdb.parent.mkdir(parents=True)
        with closing(sqlite3.connect(cdb)) as con:
            con.execute("CREATE TABLE ClusterCommunicationBandwidth(hccl_op_name TEXT, group_name TEXT, rank_id INTEGER, step TEXT, band_type TEXT, transit_size REAL, transit_time REAL, bandwidth REAL, large_packet_ratio REAL)")
            con.execute("INSERT INTO ClusterCommunicationBandwidth VALUES('allreduce_0', 'tp', 0, '1', 'RDMA', 8.0, 20.0, 0.4, 0.0)")
            con.execute("CREATE TABLE ClusterCommunicationMatrix(src_rank INTEGER, dst_rank INTEGER, group_name TEXT, transport_type TEXT, transit_size REAL, transit_time REAL, bandwidth REAL)")
            con.execute("INSERT INTO ClusterCommunicationMatrix VALUES(0, 1, 'tp', 'RDMA', 8.0, 20.0, 0.4)")
            con.commit()

        run = self.root / "run_comm_sup"
        req = self.root / "req_comm_sup.json"
        req.write_text(json.dumps({
            "input_roots": [str(src)], "output_root": str(run),
            "goal": "communication", "window_selection": {"kind": "full_range", "confirmation": "explicit"},
        }), encoding="utf-8")
        pr = self.call("prepare", "--request", req)
        self.assertEqual(pr.returncode, 0, pr.stderr)
        rc = self.call("topic", "--run-dir", run, "--name", "communication")
        self.assertEqual(rc.returncode, 0, rc.stderr)
        tjson = json.loads((run / "topics" / "communication.json").read_text(encoding="utf-8"))
        supported_codes = [f["claim_code"] for f in tjson["findings"] if f["verification_state"] == "supported"]
        self.assertIn("SLOW_COMMUNICATION_LINK_SUSPECTED", supported_codes)
        self.assertEqual(self.call("finalize", "--run-dir", run).returncode, 0)
        summ = (run / "summary.md").read_text(encoding="utf-8")
        self.assertIn("跨卡快慢卡与慢链路正交归因", summ)

    def test_memory_reconciliation_p0_p4_and_safetensors_header(self):
        src = self.root / "mem_p0_p4_src"
        r0 = src / "rank_0"
        r0.mkdir(parents=True)
        (r0 / "kernel_details.csv").write_text(
            "Step Id,Name,Type,Accelerator Core,Start Time(us),Duration(us)\n"
            "1,MatMul,compute,AI_CORE,100,200\n",
            encoding="utf-8",
        )
        (r0 / "memory_record.csv").write_text(
            "Component,Timestamp(ns),Total Allocated(MB),Total Reserved(MB),Device Id\n"
            "PTA,1000,1024.0,1536.0,0\n",
            encoding="utf-8",
        )
        (r0 / "npu_module_mem.csv").write_text(
            "Component,Total Reserved(MB),Device Id\n"
            "PTA,1536.0,0\n"
            "HCCL,256.0,0\n",
            encoding="utf-8",
        )
        (r0 / "operator_memory.csv").write_text(
            "Name,Size(KB),Allocation Time(ns),Release Time(ns),Total Allocated(MB)\n"
            "kv_cache,65536,1000,,1024.0\n",
            encoding="utf-8",
        )
        # Safetensors with 8-byte header + JSON metadata only (zero full-tensor allocation)
        st_path = src / "model-00001-of-00001.safetensors"
        header = json.dumps({
            "__metadata__": {"format": "pt"},
            "model.layers.0.weight": {"dtype": "BF16", "shape": [2048, 2048], "data_offsets": [0, 8388608]},
        }).encode("utf-8")
        st_path.write_bytes(struct.pack("<Q", len(header)) + header + b"\x00" * 16)
        (src / "config.json").write_text(json.dumps({
            "hidden_size": 2048, "num_hidden_layers": 2, "num_attention_heads": 16,
            "vocab_size": 32000, "intermediate_size": 5632, "torch_dtype": "bfloat16",
        }), encoding="utf-8")

        bundle = collect([str(src)])
        st = bundle["ancillary"]["safetensors_weights"][0]
        self.assertEqual(st["tensor_count"], 1)
        self.assertAlmostEqual(st["total_weight_mb"], 8.0, places=2)
        self.assertTrue(bundle["ancillary"]["model_config_mem_est"])
        rec = reconcile_memory_p0_p4(bundle["ancillary"])
        self.assertIsNotNone(rec)
        r0_rec = next(iter(rec["by_rank"].values()))
        # Allocator fragmentation = 1536 - 1024 = 512 MB; PTA is NOT double-counted with HCCL
        self.assertAlmostEqual(r0_rec["allocator_fragmentation_mb"], 512.0, places=2)
        self.assertAlmostEqual(r0_rec["p0_non_pta_modules_mb"], 256.0, places=2)
        self.assertAlmostEqual(r0_rec["residual_mb"], 0.0, places=2)

        run = self.root / "run_mem_rec"
        req = self.root / "req_mem_rec.json"
        req.write_text(json.dumps({
            "input_roots": [str(src)], "output_root": str(run),
            "goal": "memory", "window_selection": {"kind": "steps", "steps": ["1"]},
        }), encoding="utf-8")
        self.assertEqual(self.call("prepare", "--request", req).returncode, 0)
        inv = json.loads((run / "inventory.json").read_text(encoding="utf-8"))
        self.assertIsNotNone(inv["ancillary"]["memory_reconciliation"])
        self.assertEqual(self.call("topic", "--run-dir", run, "--name", "memory").returncode, 0)
        self.assertEqual(self.call("finalize", "--run-dir", run).returncode, 0)
        summ = (run / "summary.md").read_text(encoding="utf-8")
        self.assertIn("P0–P4 显存对账参考", summ)
        self.assertIn(".safetensors", summ)

    def test_validate_topic_supported_requires_two_distinct_sources(self):
        src = self.root / "val_src"
        src.mkdir()
        (src / "kernel_details.csv").write_text(
            "Step Id,Name,Type,Accelerator Core,Start Time(us),Duration(us)\n1,MatMul,compute,AI_CORE,10,500\n",
            encoding="utf-8",
        )
        run = self.root / "run_val"
        req = self.root / "req_val.json"
        req.write_text(json.dumps({
            "input_roots": [str(src)], "output_root": str(run),
            "goal": "compute", "window_selection": {"kind": "steps", "steps": ["1"]},
        }), encoding="utf-8")
        self.assertEqual(self.call("prepare", "--request", req).returncode, 0)
        ctx = json.loads((run / "context.json").read_text(encoding="utf-8"))
        obs_list = json.loads((run / "observations.json").read_text(encoding="utf-8"))
        obs_id = obs_list[0]["observation_id"]
        obs_scope = obs_list[0]["scope"]
        bad_topic = self.root / "bad_supported.json"
        bad_topic.write_text(json.dumps({
            "topic": "compute", "context_hash": ctx["context_hash"], "topic_status": "limited",
            "checks": [{"check_id": "compute.offline_evidence", "required": True, "status": "limited"}],
            "findings": [{
                "kind": "hypothesis",
                "claim_code": "AICPU_COMPUTE_FALLBACK",
                "verification_state": "supported",
                "observation_refs": [obs_id],
                "supporting_evidence": [f"observations:{obs_id}"],
                "scope": obs_scope,
            }],
        }), encoding="utf-8")
        res = self.call("validate-topic", "--run-dir", run, "--result", bad_topic)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("UNSUPPORTED_CLAIM", res.stderr)

    def test_memory_supported_findings_and_tp_weight_sharding(self):
        src = self.root / "mem_sup_src"
        pt = src / "nodeT_100_20251105_ascend_pt"
        out = pt / "ASCEND_PROFILER_OUTPUT"
        out.mkdir(parents=True)
        (pt / "profiler_info_0.json").write_text('{"rank_id":0,"config":{"common_config":{"profile_memory":true}}}', encoding="utf-8")
        (pt / "profiler_metadata.json").write_text(json.dumps({
            "parallel_group_info": {"grp_tp": {"group_name": "tp", "global_ranks": [0, 1]}},
        }), encoding="utf-8")
        (out / "kernel_details.csv").write_text("Step Id,Name,Accelerator Core,Start Time(us),Duration(us)\n1,MatMul,AI_CORE,100,100\n", encoding="utf-8")
        (out / "memory_record.csv").write_text(
            "Component,Timestamp(ns),Total Allocated(MB),Total Reserved(MB),Device Id\n"
            "PTA,1000,1024.0,2048.0,0\n",
            encoding="utf-8",
        )
        (out / "npu_module_mem.csv").write_text("Component,Total Reserved(MB),Device Id\nPTA,2048.0,0\nHCCL,256.0,0\n", encoding="utf-8")
        (out / "operator_memory.csv").write_text(
            "Name,Size(KB),Allocation Time(ns),Release Time(ns),Total Allocated(MB)\n"
            "kv_cache,65536,1000,,1024.0\n",
            encoding="utf-8",
        )
        (out / "memscope_dump_0.csv").write_text(
            "ID,Event,Name,Timestamp(ns),Process Id,Thread Id,Device Id,Ptr,Attr\n"
            '1,MALLOC,kv_cache,1000,1,1,0,0x10,"{""addr"":""0x10"",""size"":10485760,""used"":10485760,""total"":20971520,""owner"":""kv""}"\n'
            '2,MALLOC,kv_cache,2000,1,1,0,0x20,"{""addr"":""0x20"",""size"":20971520,""used"":31457280,""total"":41943040,""owner"":""kv""}"\n'
            '3,OOM,alloc_fail,3000,1,1,0,0x0,"{""size"":67108864,""owner"":""kv""}"\n',
            encoding="utf-8",
        )
        st_path = src / "model.safetensors"
        header = json.dumps({"w": {"dtype": "BF16", "shape": [2048, 2048], "data_offsets": [0, 8388608]}}).encode("utf-8")
        st_path.write_bytes(struct.pack("<Q", len(header)) + header + b"\x00" * 16)

        run = self.root / "run_mem_findings"
        req = self.root / "req_mem_findings.json"
        req.write_text(json.dumps({
            "input_roots": [str(src)], "output_root": str(run),
            "goal": "memory", "window_selection": {"kind": "steps", "steps": ["1"]},
        }), encoding="utf-8")
        self.assertEqual(self.call("prepare", "--request", req).returncode, 0)
        inv = json.loads((run / "inventory.json").read_text(encoding="utf-8"))
        mrec = inv["ancillary"]["memory_reconciliation"]
        self.assertEqual(mrec["inferred_tp_size"], 2)
        self.assertAlmostEqual(mrec["p3_per_rank_weight_mb"], 4.0, places=2)
        rc = self.call("topic", "--run-dir", run, "--name", "memory")
        self.assertEqual(rc.returncode, 0, rc.stderr)
        tmem = json.loads((run / "topics" / "memory.json").read_text(encoding="utf-8"))
        sup_codes = {f["claim_code"] for f in tmem["findings"] if f["verification_state"] == "supported"}
        self.assertIn("MEMORY_OOM_OR_LEAK_CANDIDATE", sup_codes)
        self.assertIn("MEMORY_ALLOCATOR_FRAGMENTATION", sup_codes)
        self.assertEqual(self.call("finalize", "--run-dir", run).returncode, 0)
        summ = (run / "summary.md").read_text(encoding="utf-8")
        self.assertIn("TP=2", summ)

    def test_trace_only_primary_extraction_and_clock_relation(self):
        src = self.root / "trace_only_cluster"
        for idx in (0, 1):
            rdir = src / "node_A" / f"rank_{idx}"
            rdir.mkdir(parents=True)
            (rdir / f"profiler_info_{idx}.json").write_text(json.dumps({
                "rank_id": idx,
                "start_info": {"syscnt_enable": True, "freq": 2600},
                "end_info": {"collectionTimeEnd": 1_000_000_000_000 + idx * 100_000, "MonotonicTimeEnd": 500_000_000_000},
            }), encoding="utf-8")
            (rdir / "trace_view.json").write_text(json.dumps({"traceEvents": [
                {"ph": "M", "name": "process_name", "pid": 1, "args": {"name": "Ascend Hardware"}},
                {"ph": "X", "cat": "user_annotation", "name": "ProfilerStep#1", "pid": 0, "tid": 1, "ts": 1000, "dur": 2000},
                {"ph": "X", "cat": "cpu_op", "name": "aten::linear", "pid": 0, "tid": 1, "ts": 1050, "dur": 400},
                {"ph": "X", "cat": "AI_CORE", "name": "MatMulV2", "pid": 1, "tid": 2, "ts": 1200 + idx * 5000, "dur": 1000},
            ]}), encoding="utf-8")
        bundle = collect([str(src)])
        self.assertTrue(bundle["capabilities"]["trace_only"])
        self.assertTrue(bundle["capabilities"]["device_timeline"])
        self.assertFalse(bundle["capabilities"]["pmu"])
        self.assertEqual(len(bundle["events"]), 2)
        self.assertEqual(bundle["events"][0]["step"], "1")

        run = self.root / "run_trace_only"
        req = self.root / "req_trace_only.json"
        req.write_text(json.dumps({
            "input_roots": [str(src)], "output_root": str(run),
            "goal": "overview", "window_selection": {"kind": "steps", "steps": ["1"]},
        }), encoding="utf-8")
        self.assertEqual(self.call("analyze", "--request", req, "--facts-only").returncode, 0)
        ctx = json.loads((run / "context.json").read_text(encoding="utf-8"))
        self.assertEqual(ctx["clock_relation"], "same_node_verified")


if __name__ == "__main__":
    unittest.main()
