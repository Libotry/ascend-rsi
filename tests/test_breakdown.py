"""Offline tests for semantic block classification and E2E -> Stage -> Steady-State breakdown."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from ascend_rsi.breakdown import build_hierarchical_breakdown, classify_semantic_block, summarize_semantic_blocks

ROOT = Path(__file__).resolve().parents[1]


class BreakdownTests(unittest.TestCase):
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

    def test_semantic_block_classification_and_conservation(self):
        events = [
            {"rank_key": "n:0", "activity": "device", "kind": "compute", "name": "PagedAttention", "start_ns": 0, "end_ns": 2_000_000, "pmu": {"core": "AI_CORE"}},
            {"rank_key": "n:0", "activity": "device", "kind": "compute", "name": "MoeInitRouting", "start_ns": 2_000_000, "end_ns": 3_000_000, "pmu": {"core": "AI_VECTOR_CORE"}},
            {"rank_key": "n:0", "activity": "device", "kind": "fused", "name": "MoeDistributeDispatch", "start_ns": 3_000_000, "end_ns": 5_000_000, "pmu": {"core": "MIX_AIC"}},
            {"rank_key": "n:0", "activity": "device", "kind": "compute", "name": "MatMulV2", "start_ns": 5_000_000, "end_ns": 7_000_000, "pmu": {"core": "AI_CORE"}},
            {"rank_key": "n:0", "activity": "device", "kind": "compute", "name": "RmsNorm", "start_ns": 7_000_000, "end_ns": 7_500_000, "pmu": {"core": "AI_VECTOR_CORE"}},
            {"rank_key": "n:0", "activity": "device", "kind": "compute", "name": "Cast", "start_ns": 7_500_000, "end_ns": 8_000_000, "pmu": {"core": "AI_VECTOR_CORE"}},
            {"rank_key": "n:0", "activity": "device", "kind": "communication", "name": "hcom_allReduce_", "start_ns": 6_000_000, "end_ns": 9_000_000},
            {"rank_key": "n:0", "activity": "device", "kind": "compute", "name": "Add", "start_ns": 9_000_000, "end_ns": 9_500_000},
            {"rank_key": "n:0", "activity": "device", "kind": "sync", "name": "Event_Record", "start_ns": 9_500_000, "end_ns": 9_600_000},
        ]
        blocks = [classify_semantic_block(e) for e in events]
        self.assertEqual(blocks, [
            "attention", "moe_compute", "moe_fused_comm", "mlp_gemm", "norm",
            "layout_cast", "communication", "elementwise_memory", "sync_event",
        ])
        sem = summarize_semantic_blocks(events)
        self.assertTrue(sem["conservation"]["conserved"])
        self.assertAlmostEqual(sem["conservation"]["device_activity_sum_ms"], 11.6, places=2)
        self.assertAlmostEqual(sem["conservation"]["device_busy_union_ms"], 9.6, places=2)
        engines = {e["engine"] for e in sem["execution_engines"]}
        self.assertTrue({"AI_CORE", "AI_VECTOR_CORE", "MIX_AIC", "HCCL"} <= engines)

    def test_csv_multistep_warmup_steady_state_and_cli_summary(self):
        src = self.root / "csv_steps"; src.mkdir()
        rows = [
            "Step Id,Name,Accelerator Core,Start Time(us),Duration(us),Input Shapes",
            '1,PromptFlashAttention,AI_CORE,0,20000,"1024,1280"',
            '2,IncreFlashAttention,AI_CORE,25000,15000,"1,1280"',
            '3,IncreFlashAttention,AI_CORE,45000,4000,"1,1280"',
            '4,IncreFlashAttention,AI_CORE,52000,4100,"1,1280"',
            '5,IncreFlashAttention,AI_CORE,59000,3900,"1,1280"',
            '6,IncreFlashAttention,AI_CORE,66000,12000,"1,1280"',
        ]
        (src / "kernel_details.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
        run = self.root / "run_steps"
        req = self.root / "req_steps.json"
        req.write_text(json.dumps({
            "input_roots": [str(src)], "output_root": str(run),
            "goal": "overview", "window_selection": {"kind": "full_range", "confirmation": "explicit"},
        }), encoding="utf-8")
        res = self.call("analyze", "--request", req, "--facts-only")
        self.assertEqual(res.returncode, 0, res.stderr)
        inv = json.loads((run / "inventory.json").read_text(encoding="utf-8"))
        bd = inv["ancillary"]["breakdown"]["by_rank"]["unknown:unknown"]
        st = bd["step_decomposition"]
        self.assertTrue(st["steady_state_available"])
        self.assertEqual(st["warmup_step_count"], 2)
        self.assertEqual(st["steady_step_count"], 4)
        self.assertEqual([w["step_id"] for w in st["warmup_steps"]], ["1", "2"])
        self.assertEqual(st["anomalies"][0]["step_id"], "6")
        self.assertEqual(st["anomalies"][0]["reason"], "late_step_jitter_outlier")
        summ = (run / "summary.md").read_text(encoding="utf-8")
        self.assertIn("语义块归类", summ)
        self.assertIn("稳态 Step 统计", summ)
        self.assertIn("稳态漂移告警", summ)

    def test_sqlite_mstx_stages_profiler_steps_and_anchor_override(self):
        src = self.root / "db_src" / "rank_0"; src.mkdir(parents=True)
        db = src / "ascend_pytorch_profiler_0.db"
        with closing(sqlite3.connect(db)) as con:
            con.execute("CREATE TABLE STRING_IDS(id INTEGER, value TEXT)")
            con.executemany("INSERT INTO STRING_IDS VALUES(?,?)", [
                (1, "MatMul"), (2, "AI_CORE"), (3, "actor_update"), (4, "rollout"),
                (5, "ProfilerStep#1"), (6, "ProfilerStep#2"), (7, "ProfilerStep#3"),
                (8, "forward"),
            ])
            con.execute("CREATE TABLE COMPUTE_TASK_INFO(globalTaskId INTEGER, name INTEGER, taskType INTEGER)")
            con.executemany("INSERT INTO COMPUTE_TASK_INFO VALUES(?,?,?)", [(1, 1, 2), (2, 1, 2), (3, 1, 2), (4, 1, 2)])
            con.execute("CREATE TABLE TASK(startNs INTEGER, endNs INTEGER, streamId INTEGER, globalTaskId INTEGER)")
            con.executemany("INSERT INTO TASK VALUES(?,?,?,?)", [
                (1_000_000, 11_000_000, 0, 1),
                (15_000_000, 19_000_000, 0, 2),
                (25_000_000, 29_000_000, 0, 3),
                (35_000_000, 39_000_000, 0, 4),
            ])
            con.execute("CREATE TABLE MSTX_EVENTS(name INTEGER, startNs INTEGER, endNs INTEGER)")
            con.executemany("INSERT INTO MSTX_EVENTS VALUES(?,?,?)", [
                (3, 1_000_000, 12_000_000),
                (4, 15_000_000, 40_000_000),
            ])
            con.execute("CREATE TABLE PYTORCH_API(name INTEGER, startNs INTEGER, endNs INTEGER)")
            con.executemany("INSERT INTO PYTORCH_API VALUES(?,?,?)", [
                (5, 1_000_000, 12_000_000),
                (6, 15_000_000, 20_000_000),
                (7, 25_000_000, 30_000_000),
                (8, 15_000_000, 19_500_000),
                (8, 25_000_000, 29_500_000),
                (8, 35_000_000, 39_500_000),
            ])
            con.commit()

        run = self.root / "run_db"
        req = self.root / "req_db.json"
        req.write_text(json.dumps({
            "input_roots": [str(src)], "output_root": str(run),
            "goal": "overview", "window_selection": {"kind": "full_range", "confirmation": "explicit"},
        }), encoding="utf-8")
        r = self.call("analyze", "--request", req, "--facts-only", "--anchor", "forward")
        self.assertEqual(r.returncode, 0, r.stderr)
        inv = json.loads((run / "inventory.json").read_text(encoding="utf-8"))
        bd = inv["ancillary"]["breakdown"]["by_rank"]["unknown:0"]
        self.assertEqual(bd["framework_hint"]["framework"], "verl")
        self.assertEqual(bd["stage_decomposition"]["source"], "mstx_events")
        self.assertEqual(bd["step_decomposition"]["step_count"], 3)
        self.assertEqual(bd["step_decomposition"]["steps"][0]["step_id"], "forward#1")
        self.assertAlmostEqual(bd["step_decomposition"]["steady_state_stats"]["mean_ms"], 4.5, places=2)


if __name__ == "__main__":
    unittest.main()
