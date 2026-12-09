"""Self-contained CPU-only tests for offline Host-to-Device correlation."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from ascend_rsi.correlate import correlate_sqlite, correlate_trace, gap_intervals, iter_trace_events

ROOT = Path(__file__).resolve().parents[1]


class CorrelateUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_gap_intervals_exact(self):
        gaps = gap_intervals([(100, 200), (150, 250), (500, 600)], 0, 1000)
        self.assertEqual(gaps, [(0, 100), (250, 500), (600, 1000)])

    def test_sqlite_correlation_and_aclgraph_ambiguity(self):
        db = self.root / "ascend.db"
        with closing(sqlite3.connect(db)) as con:
            con.execute("CREATE TABLE STRING_IDS(id INTEGER, value TEXT)")
            con.executemany("INSERT INTO STRING_IDS VALUES(?,?)", [
                (1, "aclnnLaunch"), (2, "aten::matmul"), (3, "python_prep"),
            ])
            con.execute("CREATE TABLE CONNECTION_IDS(id INTEGER, connectionId INTEGER)")
            con.execute("INSERT INTO CONNECTION_IDS VALUES(101, 501)")
            con.execute("CREATE TABLE CANN_API(name INTEGER, startNs INTEGER, endNs INTEGER, globalTid INTEGER, connectionId INTEGER)")
            con.execute("INSERT INTO CANN_API VALUES(1, 1000000, 1200000, 77, 501)")
            con.execute("CREATE TABLE PYTORCH_API(name INTEGER, startNs INTEGER, endNs INTEGER, globalTid INTEGER, connectionId INTEGER)")
            con.executemany("INSERT INTO PYTORCH_API VALUES(?,?,?,?,?)", [
                (2, 900000, 1300000, 77, 101),
                (3, 2100000, 4800000, 77, None),  # spans the device gap [2ms, 5ms)
            ])
            con.execute("CREATE TABLE TASK(startNs INTEGER, endNs INTEGER, connectionId INTEGER, globalTaskId INTEGER, streamId INTEGER)")
            con.executemany("INSERT INTO TASK VALUES(?,?,?,?,?)", [
                (1500000, 2000000, 501, 9, 0),    # uniquely associated to CANN 501 / PyTorch 101; gap=0.3ms
                (5000000, 6000000, None, 9, 0),   # repeated globalTaskId=9 (ACLGraph replay!)
            ])
            con.commit()
        res = correlate_sqlite(db, rank_key="node:0", window_id="w1", start_ns=1000000, end_ns=6000000, min_gap_ms=0.5)
        self.assertEqual(res["backend"], "sqlite")
        self.assertEqual(res["host_summary"]["selected_task_count"], 2)
        self.assertEqual(res["host_summary"]["matched_task_count"], 1)
        self.assertAlmostEqual(res["host_summary"]["dispatch_gap_ms_p50"], 0.3, places=3)
        self.assertEqual(res["aclgraph"]["ambiguous_count"], 1)
        self.assertTrue(res["correlated_calls"][0]["ambiguous_global_task_id"])
        self.assertEqual(res["correlated_calls"][0]["cann"]["name"], "aclnnLaunch")
        self.assertEqual(res["correlated_calls"][0]["pytorch"]["name"], "aten::matmul")
        # Largest gap is [2ms, 5ms) = 3.0 ms, covered by python_prep [2.1ms, 4.8ms) = 2.7 ms
        gap = res["device_gaps"][0]
        self.assertAlmostEqual(gap["device_uncovered_ms"], 3.0, places=3)
        self.assertAlmostEqual(gap["host_covered_ms"], 2.7, places=3)
        self.assertEqual(gap["top_host_contributors"][0]["name"], "python_prep")

    def test_chrome_trace_streaming_both_roots_and_gap_attribution(self):
        events = [
            {"ph": "X", "cat": "python_function", "name": "model.py(10): slow_prep", "ts": 1000.0, "dur": 4000.0, "tid": 1},
            {"ph": "X", "cat": "cpu_op", "name": "aten::item", "ts": 1500.0, "dur": 2500.0, "tid": 1, "args": {"Call stack": "model.py(10): slow_prep"}},
            {"ph": "s", "cat": "HostToDevice", "id": "f1", "ts": 4900.0},
            {"ph": "f", "cat": "HostToDevice", "id": "f1", "ts": 5000.0},
            {"ph": "s", "cat": "async_npu", "id": "n1", "ts": 4500.0},
            {"ph": "f", "cat": "async_npu", "id": "n1", "ts": 5000.0},
        ]
        # Bare array root
        arr_trace = self.root / "trace_view.json"
        arr_trace.write_text(json.dumps(events), encoding="utf-8")
        self.assertEqual(len(list(iter_trace_events(arr_trace))), len(events))
        # Object root with traceEvents
        obj_trace = self.root / "obj_trace.json"
        obj_trace.write_text(json.dumps({"metadata": {"v": 1}, "traceEvents": events}), encoding="utf-8")
        self.assertEqual(len(list(iter_trace_events(obj_trace))), len(events))

        res = correlate_trace(
            arr_trace, [(0, 1_000_000), (5_000_000, 6_000_000)],
            rank_key="node:1", window_id="step-4", start_ns=0, end_ns=6_000_000, min_gap_ms=1.0,
        )
        self.assertEqual(res["backend"], "chrome_trace")
        self.assertEqual(res["host_summary"]["host_to_device_flows"], 1)
        self.assertAlmostEqual(res["host_summary"]["host_to_device_ms_p50"], 0.1, places=3)
        self.assertAlmostEqual(res["host_summary"]["torch_to_npu_ms_p50"], 0.5, places=3)
        gap = res["device_gaps"][0]
        self.assertAlmostEqual(gap["device_uncovered_ms"], 4.0, places=3)
        self.assertAlmostEqual(gap["host_covered_ms"], 4.0, places=3)
        names = [c["name"] for c in gap["top_host_contributors"]]
        self.assertIn("model.py(10): slow_prep", names)
        self.assertIn("aten::item", names)
        self.assertEqual(len(res["correlated_calls"]), 2)

    def test_chrome_trace_flow_links_host_op_and_call_stack(self):
        trace = self.root / "trace_calls.json"
        trace.write_text(json.dumps([
            {"ph": "X", "cat": "cpu_op", "name": "aten::linear", "ts": 100.0, "dur": 400.0, "tid": 7, "args": {"Call stack": "layer.py(88): forward"}},
            {"ph": "s", "cat": "async_npu", "id": "flow_9", "ts": 250.0, "tid": 7},
            {"ph": "f", "cat": "async_npu", "id": "flow_9", "ts": 1250.0},
        ]), encoding="utf-8")
        res = correlate_trace(
            trace, [(1_250_000, 1_500_000)],
            rank_key="node:0", window_id="w0", start_ns=0, end_ns=2_000_000, min_gap_ms=0.5,
        )
        self.assertEqual(len(res["correlated_calls"]), 1)
        call = res["correlated_calls"][0]
        self.assertEqual(call["source"], "flow_correlation")
        self.assertEqual(call["flow_id"], "flow_9")
        self.assertAlmostEqual(call["launch_latency_ms"], 1.0, places=3)
        self.assertEqual(call["host_op"]["name"], "aten::linear")
        self.assertIn("layer.py(88): forward", call["host_op"]["call_stack"])

    def test_cli_prepare_correlate_finalize_and_immutable_guard(self):
        pt = self.root / "nodeX_999_20251105_ascend_pt"
        out_dir = pt / "ASCEND_PROFILER_OUTPUT"
        out_dir.mkdir(parents=True)
        (pt / "profiler_info_1.json").write_text('{"rank_id": 1}', encoding="utf-8")
        (out_dir / "kernel_details.csv").write_text(
            "Step Id,Name,Accelerator Core,Start Time(us),Duration(us)\n"
            "4,MatMul,AI_CORE,1000,500\n"
            "4,MatMul,AI_CORE,6500,500\n",
            encoding="utf-8",
        )
        (out_dir / "trace_view.json").write_text(json.dumps([
            {"ph": "X", "cat": "python_function", "name": "worker.py(42): sync_wait", "ts": 1600.0, "dur": 4500.0, "tid": 1},
            {"ph": "s", "cat": "HostToDevice", "id": "1", "ts": 6400.0},
            {"ph": "f", "cat": "HostToDevice", "id": "1", "ts": 6500.0},
        ]), encoding="utf-8")
        run_dir = self.root / "run"
        req = self.root / "req.json"
        req.write_text(json.dumps({
            "input_roots": [str(self.root / "nodeX_999_20251105_ascend_pt")],
            "output_root": str(run_dir),
            "goal": "schedule",
            "window_selection": {"kind": "steps", "steps": ["4"]},
        }), encoding="utf-8")

        def call(*args):
            return subprocess.run(
                [sys.executable, str(ROOT / "shared/scripts/analyze.py"), *map(str, args)],
                capture_output=True, text=True, encoding="utf-8",
            )

        self.assertEqual(call("prepare", "--request", req).returncode, 0)
        rc = call("correlate", "--run-dir", run_dir, "--rank", "1", "--min-gap-ms", "1.0")
        self.assertEqual(rc.returncode, 0, rc.stderr)
        self.assertEqual(json.loads(rc.stdout)["backend"], "chrome_trace")
        self.assertEqual(call("topic", "--run-dir", run_dir, "--name", "schedule").returncode, 0)
        self.assertEqual(call("finalize", "--run-dir", run_dir).returncode, 0)
        summary_md = (run_dir / "summary.md").read_text(encoding="utf-8")
        self.assertIn("worker.py(42): sync_wait", summary_md)
        # Finalized run rejects in-place correlate, allows external --output
        blocked = call("correlate", "--run-dir", run_dir, "--rank", "1")
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("OUTPUT_CONFLICT", blocked.stderr)
        ext = self.root / "ext_corr.json"
        ok_ext = call("correlate", "--run-dir", run_dir, "--rank", "1", "--output", ext)
        self.assertEqual(ok_ext.returncode, 0, ok_ext.stderr)
        self.assertTrue(ext.exists())


if __name__ == "__main__":
    unittest.main()
