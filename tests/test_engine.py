"""Self-contained CPU-only tests; all source fixtures are closed before reading."""
import csv
from contextlib import closing
import hashlib
from pathlib import Path
import random
import sqlite3
import tempfile
import unittest

from ascend_rsi.engine import EngineError, collect, summarize
from ascend_rsi.intervals import distribution, merge_intervals, subtract_length, type7, union_length


def event(start, end, kind="compute", rank="n:0", **extra):
    return dict(start_ns=start, end_ns=end, kind=kind, rank_key=rank,
                name="kernel", **extra)


class IntervalTests(unittest.TestCase):
    def test_union_sum_and_subtraction_oracle(self):
        intervals = [(0, 10), (5, 15), (20, 22), (22, 23), (5, 5)]
        self.assertEqual(merge_intervals(intervals), [(0, 15), (20, 23)])
        self.assertEqual(union_length(intervals), 18)
        self.assertEqual(subtract_length(intervals, [(3, 7), (9, 21)]), 7)

    def test_fixed_seed_pointset_properties(self):
        rng = random.Random(741)
        for _ in range(100):
            a = [tuple(sorted((rng.randrange(30), rng.randrange(30)))) for _ in range(10)]
            b = [tuple(sorted((rng.randrange(30), rng.randrange(30)))) for _ in range(7)]
            points_a = {x for left, right in a for x in range(left, right)}
            points_b = {x for left, right in b for x in range(left, right)}
            self.assertEqual(union_length(a), len(points_a))
            self.assertEqual(subtract_length(a, b), len(points_a - points_b))

    def test_type7_not_nearest_rank(self):
        self.assertEqual(type7([10, 20, 30, 40], .9), 37)
        self.assertEqual(type7([10, 20, 30, 40], .5), 25)
        self.assertEqual(type7([1, 2], .5), 1.5)
        self.assertIsNone(type7([], .5))
        self.assertEqual(distribution([1, 2, 3])["method"], "Type7")

    def test_precision_above_double_integer_range(self):
        base = 10**18
        self.assertEqual(type7([base + 1, base + 3], .5), base + 2)
        self.assertIsInstance(type7([base + 1, base + 3], .5), int)


class SummaryTests(unittest.TestCase):
    def test_overlap_sum_observed_and_window(self):
        result = summarize([event(10, 30), event(20, 40, "communication"), event(50, 60)],
                           [dict(window_id="w", start_ns=0, end_ns=100, rank_key="n:0")],
                           capabilities={"communication": True})
        row = result["rows"][0]
        expected = dict(window_duration_ns=100, observed_span_ns=50,
                        device_busy_union_ns=40, device_activity_sum_ns=50,
                        uncovered_observed_ns=10, uncovered_window_ns=60,
                        compute_union_ns=30, comm_union_ns=20,
                        compute_comm_overlap_ns=10, exposed_comm_ns=10,
                        clipped_event_count=0, complete_event_count=3)
        for key, value in expected.items():
            self.assertEqual(row[key], value, key)
            self.assertIsInstance(row[key], int, key)

    def test_clipped_calls_excluded_type7(self):
        result = summarize([event(-20, 10), event(20, 30), event(35, 55), event(60, 90), event(90, 120)],
                           [dict(window_id="w", rank_key="n:0", start_ns=0, end_ns=100)])
        row, hot = result["rows"][0], result["hotspots"][0]
        self.assertEqual(row["clipped_event_count"], 2)
        self.assertEqual(row["device_activity_sum_ns"], 80)
        self.assertEqual(row["distribution"]["count"], 3)
        self.assertEqual(row["distribution"]["p90_ns"], 28)
        self.assertEqual(hot["distribution"]["p50_ns"], 20)
        self.assertEqual(hot["count"], 5)
        self.assertEqual(hot["clipped_event_count"], 2)

    def test_no_communication_is_unknown_without_capability(self):
        row = summarize([event(0, 10)])["rows"][0]
        self.assertIsNone(row["comm_union_ns"])
        self.assertIsNone(row["compute_comm_overlap_ns"])
        self.assertIsNone(row["exposed_comm_ns"])
        row = summarize([event(0, 10)], capabilities={"communication": True})["rows"][0]
        self.assertEqual(row["comm_union_ns"], 0)
        self.assertEqual(row["exposed_comm_ns"], 0)

    def test_rank_capability_overrides_global(self):
        row = summarize([event(0, 10)], capabilities={"communication": True,
                        "by_rank": {"n:0": {"communication": False}}})["rows"][0]
        self.assertIsNone(row["exposed_comm_ns"])

    def test_fused_busy_once_and_exposure_unknown(self):
        row = summarize([event(0, 10, "fused"), event(5, 15, "communication")],
                        capabilities={"communication": True})["rows"][0]
        self.assertEqual(row["device_busy_union_ns"], 15)
        self.assertEqual(row["device_activity_sum_ns"], 20)
        self.assertIsNone(row["exposed_comm_ns"])

    def test_logical_op_not_device_busy(self):
        result = summarize([event(0, 20, activity="logical_op")])
        self.assertFalse(result["rows"][0]["available"])
        self.assertIsNone(result["rows"][0]["device_busy_union_ns"])
        self.assertEqual(result["hotspots"][0]["duration_ns"], 20)

    def test_no_clock_no_cross_rank_union(self):
        rows = summarize([event(0, 10), event(5, 15, rank="n:1")])["rows"]
        self.assertEqual(len(rows), 2)
        self.assertEqual([r["device_busy_union_ns"] for r in rows], [10, 10])

    def test_separate_clock_domains_and_reject_explicit_mixing(self):
        events = [event(0, 10, clock_domain="a"), event(0, 20, clock_domain="b")]
        self.assertEqual(len(summarize(events)["rows"]), 2)
        with self.assertRaises(EngineError) as caught:
            summarize(events, [dict(window_id="w", rank_key="n:0", start_ns=0, end_ns=20)])
        self.assertEqual(caught.exception.code, "unaligned_clock")

    def test_empty_window_not_fabricated_idle(self):
        row = summarize([], [dict(window_id="w", rank_key="n:0", start_ns=0, end_ns=100)])["rows"][0]
        self.assertEqual(row["window_duration_ns"], 100)
        self.assertIsNone(row["uncovered_window_ns"])
        self.assertEqual(row["distribution"]["count"], 0)

    def test_zero_length_and_half_open_boundaries(self):
        row = summarize([event(0, 10), event(10, 20), event(11, 11)],
                        [dict(window_id="w", rank_key="n:0", start_ns=10, end_ns=20)])["rows"][0]
        self.assertEqual(row["event_count"], 1)
        self.assertEqual(row["clipped_event_count"], 0)

    def test_nanosecond_precision_large_epoch(self):
        base = 1_700_000_000_000_000_000
        row = summarize([event(base + 1, base + 4), event(base + 2, base + 8)])["rows"][0]
        self.assertEqual(row["device_busy_union_ns"], 7)
        self.assertEqual(row["device_activity_sum_ns"], 9)
        self.assertEqual(row["distribution"]["p50_ns"], 4.5)

    def test_variant_hotspots_and_top_n_per_window(self):
        result = summarize([event(0, 10, shape="[1]"), event(10, 40, shape="[2]")], top_n=1)
        self.assertEqual(len(result["hotspots"]), 1)
        self.assertEqual(result["hotspots"][0]["shape"], "[2]")

    def test_bad_input(self):
        for events, windows in [([event(0.5, 10)], None), ([event(20, 10)], None),
                                ([], [dict(window_id="x", rank_key="n:0", start_ns=0., end_ns=2)])]:
            with self.assertRaises(EngineError):
                summarize(events, windows)


class CollectTests(unittest.TestCase):
    def setUp(self):
        # Keep fixture writes inside the checkout, including under confined CI.
        self.temp = tempfile.TemporaryDirectory(prefix=".engine-test-", dir=Path(__file__).resolve().parent)
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def db(self, name="rank_0/trace.db", rank=None, start=10, end=30):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("CREATE TABLE events (id INTEGER, start_ns INTEGER, end_ns INTEGER, name TEXT, kind TEXT, rank_id TEXT)")
            connection.execute("INSERT INTO events VALUES (1,?,?, 'MatMul','compute',?)", (start, end, rank))
        return path

    def csv(self, name="rank_0/kernel_details.csv", headers=None, rows=None):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(headers or ["Name", "Start Time(us)", "Duration(us)", "Task Type"])
            writer.writerows(rows or [["MatMul", "0.001", "0.009", "AI_CORE"]])
        return path

    def test_generic_db_and_readonly_fingerprint(self):
        path = self.db()
        before = (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
        result = collect([str(self.root)])
        self.assertEqual(len(result["events"]), 1)
        self.assertEqual(result["events"][0]["rank_key"], "unknown:0")
        self.assertEqual(result["events"][0]["end_ns"], 30)
        self.assertEqual(result["sources"][0]["identity_strength"], "metadata")
        self.assertIsInstance(result["sources"][0]["mtime_ns"], str)
        self.assertFalse(result["capabilities"]["communication"])
        after = (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
        self.assertEqual(before, after)
        self.assertFalse(Path(str(path) + "-journal").exists())

    def test_csv_explicit_units_decimal_precision(self):
        self.csv(rows=[["MatMul", "1700000000000000.001", "0.003", "AI_CORE"]])
        result = collect([str(self.root)])
        item = result["events"][0]
        self.assertEqual(item["start_ns"], 1_700_000_000_000_000_001)
        self.assertEqual(item["end_ns"] - item["start_ns"], 3)
        self.assertEqual(item["kind"], "compute")

    def test_db_csv_not_double_counted(self):
        self.db()
        self.csv()
        self.csv(name="rank_0/op_summary.csv")
        result = collect([str(self.root)])
        self.assertEqual(len(result["events"]), 1)
        self.assertEqual(len(result["sources"]), 3)
        self.assertEqual(sum(s["usage"] == "supplemental_not_counted" for s in result["sources"]), 2)

    def test_csv_csv_not_double_counted(self):
        self.csv()
        self.csv(name="rank_0/op_summary.csv")
        result = collect([str(self.root)])
        self.assertEqual(len(result["events"]), 1)

    def test_multiple_db_same_rank_fails_closed(self):
        self.db()
        self.db(name="rank_0/second.db")
        with self.assertRaises(EngineError) as caught:
            collect([str(self.root)])
        self.assertEqual(caught.exception.code, "ambiguous_database")

    def test_multiple_db_distinct_row_rank_supported(self):
        self.db("a.db", rank="0")
        self.db("b.db", rank="1")
        result = collect([str(self.root)])
        self.assertEqual(len(result["events"]), 2)
        self.assertEqual(len(result["ranks"]), 2)

    def test_capture_boundary_does_not_shadow_separate_capture(self):
        self.db("PROF_one/rank_0/a.db")
        self.csv("PROF_two/rank_0/kernel_details.csv")
        result = collect([str(self.root)])
        self.assertEqual(len(result["events"]), 2)
        self.assertEqual(len(summarize(result["events"])["rows"]), 2)

    def test_duplicate_roots_not_double_read(self):
        path = self.db()
        result = collect([str(self.root), str(path)])
        self.assertEqual(len(result["sources"]), 1)
        self.assertEqual(len(result["events"]), 1)

    def test_aggregate_only_never_invent_distribution(self):
        self.csv(name="rank_0/op_statistic.csv", headers=["Op Type", "Total Time(us)", "Count"], rows=[["MatMul", "1.25", "5"]])
        result = collect([str(self.root)])
        self.assertEqual(result["events"], [])
        self.assertEqual(result["aggregate_rows"][0]["duration_ns"], 1250)
        self.assertEqual(result["aggregate_rows"][0]["count"], 5)
        self.assertIsNone(result["aggregate_rows"][0]["distribution"])
        self.assertFalse(result["capabilities"]["device_timeline"])

    def test_no_unit_never_guess(self):
        self.csv(headers=["Name", "Start Time", "Duration"], rows=[["x", "1", "3"]])
        result = collect([str(self.root)])
        self.assertEqual(result["events"], [])
        self.assertIsNone(result["aggregate_rows"][0]["duration_ns"])

    def test_row_unit_evidence(self):
        self.csv(headers=["Name", "Start Time", "Duration", "Time Unit"], rows=[["x", "1", "3", "ns"]])
        self.assertEqual(collect([str(self.root)])["events"][0]["end_ns"], 4)

    def test_step_trace_logical_only(self):
        self.csv(name="rank_0/step_trace.csv")
        result = collect([str(self.root)])
        self.assertEqual(result["events"][0]["activity"], "logical_op")
        self.assertIsNone(summarize(result["events"])["rows"][0]["device_busy_union_ns"])

    def test_json_inventory_only_even_malformed(self):
        (self.root / "trace.json").write_text('{"traceEvents":NOT_JSON', encoding="utf-8")
        result = collect([str(self.root)])
        self.assertEqual(result["events"], [])
        self.assertEqual(result["sources"][0]["usage"], "inventory_only")

    def test_wal_header_rejected_without_sidecar(self):
        path = self.db()
        content = bytearray(path.read_bytes())
        content[18] = content[19] = 2
        path.write_bytes(content)
        with self.assertRaises(EngineError) as caught:
            collect([str(self.root)])
        self.assertEqual(caught.exception.code, "unsafe_database")

    def test_each_sidecar_rejected(self):
        path = self.db()
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(path) + suffix)
            sidecar.write_bytes(b"")
            with self.assertRaises(EngineError) as caught:
                collect([str(self.root)])
            self.assertEqual(caught.exception.code, "unsafe_database")
            sidecar.unlink()

    def test_bad_schema_no_silent_fallback_to_csv(self):
        path = self.root / "trace.db"
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("CREATE TABLE TASK (startNs INTEGER)")
        self.csv()
        with self.assertRaises(EngineError) as caught:
            collect([str(self.root)])
        self.assertEqual(caught.exception.code, "unsupported_schema")

    def test_view_not_executed_as_events(self):
        path = self.root / "trace.db"
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("CREATE VIEW events AS SELECT load_extension('evil') AS start_ns, 2 AS end_ns")
        with self.assertRaises(EngineError) as caught:
            collect([str(self.root)])
        self.assertEqual(caught.exception.code, "unsupported_schema")

    def test_ascend_duplicate_global_task_never_multiplies_rows(self):
        path = self.root / "trace.db"
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("CREATE TABLE TASK (startNs INTEGER,endNs INTEGER,globalTaskId INTEGER,streamId INTEGER)")
            connection.executemany("INSERT INTO TASK VALUES(?,?,7,0)", [(0, 10), (20, 30)])
            connection.execute("CREATE TABLE COMPUTE_TASK_INFO(globalTaskId INTEGER,name INTEGER,taskType TEXT,inputShapes INTEGER)")
            connection.executemany("INSERT INTO COMPUTE_TASK_INFO VALUES(7,?,'AI_CORE',3)", [(1,), (2,)])
            connection.execute("CREATE TABLE STRING_IDS(id INTEGER,value TEXT)")
            connection.executemany("INSERT INTO STRING_IDS VALUES(?,?)", [(1, "MatMul"), (2, "Add"), (3, "[1,2]")])
        result = collect([str(self.root)])
        self.assertEqual(len(result["events"]), 2)
        self.assertEqual([e["name"] for e in result["events"]], ["unknown", "unknown"])
        self.assertTrue(any("many-to-many" in line for line in result["limitations"]))
        self.assertEqual(summarize(result["events"])["rows"][0]["device_busy_union_ns"], 20)

    def test_unique_ascend_metadata_decoded(self):
        path = self.root / "trace.db"
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("CREATE TABLE TASK(startNs INTEGER,endNs INTEGER,globalTaskId INTEGER)")
            connection.execute("INSERT INTO TASK VALUES(1,4,7)")
            connection.execute("CREATE TABLE COMPUTE_TASK_INFO(globalTaskId INTEGER,name INTEGER,taskType INTEGER,inputShapes INTEGER)")
            connection.execute("INSERT INTO COMPUTE_TASK_INFO VALUES(7,1,2,3)")
            connection.execute("CREATE TABLE STRING_IDS(id INTEGER,value TEXT)")
            connection.executemany("INSERT INTO STRING_IDS VALUES(?,?)", [(1, "MatMul"), (2, "AI_CORE"), (3, "[1,2]")])
        item = collect([str(self.root)])["events"][0]
        self.assertEqual(item["name"], "MatMul")
        self.assertEqual(item["kind"], "compute")
        self.assertEqual(item["shape"], "[1,2]")

    def test_row_file_size_depth_entries_limits(self):
        self.csv(rows=[["x", "1", "3", "AI_CORE"], ["y", "4", "2", "AI_CORE"]])
        for limits in ({"max_rows": 1}, {"max_bytes": 1}, {"max_entries": 1}):
            with self.assertRaises(EngineError) as caught:
                collect([str(self.root)], limits)
            self.assertEqual(caught.exception.code, "limit_exceeded")
        (self.root / "a" / "b").mkdir(parents=True)
        with self.assertRaises(EngineError) as caught:
            collect([str(self.root)], {"max_depth": 1})
        self.assertEqual(caught.exception.code, "limit_exceeded")

    def test_symlink_escape_rejected_if_supported(self):
        target = self.db()
        link = self.root / "linked.db"
        try:
            link.symlink_to(target)
        except OSError:
            self.skipTest("Symlink creation unavailable on this host")
        with self.assertRaises(EngineError) as caught:
            collect([str(self.root)])
        self.assertEqual(caught.exception.code, "symlink_input")

    def test_fractional_nanosecond_rejected(self):
        self.csv(rows=[["x", "0.0001", "1", "AI_CORE"]])
        with self.assertRaises(EngineError) as caught:
            collect([str(self.root)])
        self.assertEqual(caught.exception.code, "invalid_time")

    def test_invalid_limits_and_invalid_database(self):
        with self.assertRaises(EngineError) as caught:
            collect([str(self.root)], {"max_rows": 0})
        self.assertEqual(caught.exception.code, "invalid_limits")
        (self.root / "bad.db").write_bytes(b"not sqlite")
        with self.assertRaises(EngineError) as caught:
            collect([str(self.root)])
        self.assertEqual(caught.exception.code, "invalid_database")

    def test_ascend_pt_layout_dedup_pmu_comm_and_inventory_budget(self):
        pt = self.root / "nodeA_1234_20251105_ascend_pt"
        out = pt / "ASCEND_PROFILER_OUTPUT"
        ms = pt / "PROF_000001_TEST" / "mindstudio_profiler_output"
        out.mkdir(parents=True); ms.mkdir(parents=True)
        (pt / "profiler_info_3.json").write_text('{"rank_id": 3, "config": {"common_config": {"activities": ["ProfilerActivity.NPU"]}}}', encoding="utf-8")
        # Oversized unread trace_view.json must not trip max_bytes on parsed sources.
        (out / "trace_view.json").write_text("{" + " " * 2048 + "}", encoding="utf-8")
        (out / "kernel_details.csv").write_text(
            "Step Id,Name,Accelerator Core,Start Time(us),Duration(us),aic_mac_ratio,aic_mte2_ratio\n"
            "4,SubOp,AI_VECTOR_CORE,10,5,0.0,0.0\n"
            "4,GemmOp,MIX_AIC,20,10,0.3,0.8\n"
            "4,hcom_alltoall__1,HCCL,25,15,0.0,0.0\n",
            encoding="utf-8",
        )
        # Companion op_summary inside the same *_ascend_pt must not double-count.
        (ms / "op_summary_1.csv").write_text(
            "Op Name,Task Type,Task Start Time(us),Task Duration(us)\nSubOp,AI_VECTOR_CORE,10,5\n",
            encoding="utf-8",
        )
        (out / "communication.json").write_text(
            '{"step4":{"collective":{"Total Op Info":{"Communication Time Info":{"Elapse Time(ms)":15,"Transit Time(ms)":2,"Wait Time(ms)":13,"Synchronization Time(ms)":12,"Idle Time(ms)":0}},'
            '"hcom_alltoall__1@1":{"Communication Time Info":{"Elapse Time(ms)":15,"Transit Time(ms)":2,"Wait Time(ms)":13,"Synchronization Time(ms)":12,"Idle Time(ms)":0}}}}}',
            encoding="utf-8",
        )
        result = collect([str(self.root)], {"max_bytes": 1500})
        self.assertEqual(len(result["events"]), 3)
        self.assertEqual(result["ranks"][0]["rank_key"], "nodeA:3")
        self.assertEqual(result["ranks"][0]["steps"], ["4"])
        self.assertTrue(result["capabilities"]["communication"])
        self.assertTrue(result["capabilities"]["pmu"])
        self.assertEqual([e["kind"] for e in result["events"]], ["compute", "compute", "communication"])
        comm_anc = result["ancillary"]["communication"][0]
        self.assertEqual(comm_anc["total_ops"], 1)
        self.assertEqual(comm_anc["total_elapse_ms"], 15.0)
        summary = summarize(result["events"], capabilities=result["capabilities"])
        gemm = next(h for h in summary["hotspots"] if h["name"] == "GemmOp")
        self.assertAlmostEqual(gemm["pmu_avg"]["aic_mte2_ratio"], 0.8)


if __name__ == "__main__":
    unittest.main()
