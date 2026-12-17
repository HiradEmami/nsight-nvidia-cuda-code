#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""harness/images/proxy/counters.py: the per-session token counters."""
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "harness/images/proxy"))
import counters  # noqa: E402
from usage_tap import Measured  # noqa: E402


def m(model="claude-x", complete=True, cost=None, **buckets):
    b = {"input": 0, "output": 0, "cache_read": 0, "cache_write_5m": 0, "cache_write_1h": 0}
    b.update(buckets)
    return Measured(model, b, complete, cost=cost)


class CountersTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        self.path = os.path.join(self.dir, "counts.json")

    def tearDown(self):
        os.chmod(self.dir, 0o700)
        self._tmp.cleanup()

    def test_add_sums_per_model_and_bucket(self):
        c = counters.Counters(self.dir)
        c.add(m(input=10, output=5), "anthropic")
        c.add(m(input=1, cache_read=7), "anthropic")
        c.add(m("other", output=2), "anthropic")
        s = c.snapshot()
        self.assertEqual(s["models"]["claude-x"]["input"], 11)
        self.assertEqual(s["models"]["claude-x"]["output"], 5)
        self.assertEqual(s["models"]["claude-x"]["cache_read"], 7)
        self.assertEqual(s["models"]["other"]["output"], 2)

    def test_at_most_64_models_then_the_rest_fold_into_other(self):
        c = counters.Counters(self.dir)
        for i in range(100):
            c.add(m("model-%03d-%s" % (i, "x" * 300), input=1, output=2), "anthropic")
        c.add(m("model-000-" + "x" * 300, input=5), "anthropic")   # a kept model stays its own
        models = c.snapshot()["models"]
        self.assertEqual(len(models), 65)
        self.assertEqual(models[counters.OTHER], {"input": 36, "output": 72, "cache_read": 0,
                                                  "cache_write_5m": 0, "cache_write_1h": 0})
        self.assertTrue(all(len(k) <= 128 for k in models))
        self.assertEqual(models[("model-000-" + "x" * 300)[:128]]["input"], 6)
        c.flush()
        self.assertLess(os.path.getsize(self.path), 32 << 10)
        # a reload keeps the bound
        c2 = counters.Counters(self.dir)
        c2.add(m("model-new", input=1), "anthropic")
        self.assertEqual(len(c2.snapshot()["models"]), 65)
        self.assertEqual(c2.snapshot()["models"][counters.OTHER]["input"], 37)

    def test_incomplete_and_unparsed_counters(self):
        c = counters.Counters(self.dir)
        c.add(m(input=1), "anthropic")
        c.add(m(input=1, complete=False), "anthropic")
        c.add_unparsed()
        c.add_unparsed()
        c.add_incomplete()  # a response that was cut off before any usage was seen
        s = c.snapshot()
        self.assertEqual(s["incomplete"], 2)
        self.assertEqual(s["unparsed"], 2)
        self.assertEqual(s["models"]["claude-x"]["input"], 2)

    def test_flush_is_atomic_and_the_file_has_the_documented_shape(self):
        c = counters.Counters(self.dir)
        c.add(m(input=3), "anthropic")
        c.flush()
        with open(self.path) as f:
            d = json.load(f)
        self.assertEqual(set(d), {"version", "models", "incomplete", "unparsed", "updated"})
        self.assertEqual(d["version"], 1)
        self.assertIsInstance(d["updated"], float)
        self.assertEqual(d["models"]["claude-x"]["input"], 3)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o644)
        self.assertEqual(os.listdir(self.dir), ["counts.json"])

    def test_a_reader_polling_during_writes_never_sees_a_torn_file(self):
        c = counters.Counters(self.dir)
        c.flush()
        stop = threading.Event()
        bad = []
        loads = [0]

        def reader():
            while not stop.is_set():
                try:
                    with open(self.path) as f:
                        json.load(f)
                    loads[0] += 1
                except Exception as e:  # noqa: BLE001
                    bad.append(repr(e))

        def writer():
            for _ in range(100):
                c.add(m(input=1), "anthropic")
                c.flush()

        r = threading.Thread(target=reader)
        r.start()
        ws = [threading.Thread(target=writer) for _ in range(4)]
        for t in ws:
            t.start()
        for t in ws:
            t.join()
        stop.set()
        r.join()
        self.assertEqual(bad, [])
        self.assertGreater(loads[0], 0)

    def test_concurrent_adds_sum_exactly(self):
        c = counters.Counters(self.dir)

        def work():
            for _ in range(500):
                c.add(m(input=1, output=2), "anthropic")

        ts = [threading.Thread(target=work) for _ in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        s = c.snapshot()
        self.assertEqual(s["models"]["claude-x"]["input"], 4000)
        self.assertEqual(s["models"]["claude-x"]["output"], 8000)

    def test_reload_keeps_counts_across_a_new_instance(self):
        c = counters.Counters(self.dir)
        c.add(m(input=4), "anthropic")
        c.add(m(complete=False), "anthropic")
        c.add_unparsed()
        c.flush()
        c2 = counters.Counters(self.dir)
        c2.add(m(input=1), "anthropic")
        s = c2.snapshot()
        self.assertEqual(s["models"]["claude-x"]["input"], 5)
        self.assertEqual(s["incomplete"], 1)
        self.assertEqual(s["unparsed"], 1)

    def test_a_corrupt_file_is_moved_aside_and_counting_starts_empty(self):
        for bad in ("{not json", '{"version": 1, "models": []}', "[1]"):
            with open(self.path, "w") as f:
                f.write(bad)
            c = counters.Counters(self.dir)
            self.assertEqual(c.snapshot()["models"], {})
            self.assertFalse(os.path.exists(self.path))
            with open(self.path + ".corrupt") as f:
                self.assertEqual(f.read(), bad)

    def test_non_int_values_in_a_loaded_file_are_dropped(self):
        with open(self.path, "w") as f:
            json.dump({"version": 1, "models": {"a": {"input": 5, "output": -1, "cache_read": "x",
                                                      "x": True}}, "incomplete": -3,
                       "unparsed": 2, "updated": 1.0}, f)
        s = counters.Counters(self.dir).snapshot()
        self.assertEqual(s["models"], {"a": {"input": 5}})
        self.assertEqual(s["incomplete"], 0)
        self.assertEqual(s["unparsed"], 2)

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory modes")
    def test_probe_raises_oserror_on_an_unwritable_directory(self):
        c = counters.Counters(self.dir)
        c.probe()
        self.assertEqual(os.listdir(self.dir), [])
        os.chmod(self.dir, 0o500)
        with self.assertRaises(OSError):
            c.probe()
        c.add(m(input=1), "anthropic")
        c.flush()  # swallowed

    def test_the_background_flusher_writes_after_flush_every(self):
        c = counters.Counters(self.dir, flush_every=0.05)
        c.start()
        c.add(m(input=9), "anthropic")
        deadline = time.time() + 3
        while time.time() < deadline and not os.path.exists(self.path):
            time.sleep(0.02)
        with open(self.path) as f:
            self.assertEqual(json.load(f)["models"]["claude-x"]["input"], 9)
        c.stop()

    def test_stop_ends_the_flusher_writes_a_last_time_and_nothing_after(self):
        c = counters.Counters(self.dir, flush_every=60)
        c.start()
        flusher = c._thread
        c.add(m(input=4), "anthropic")
        c.stop()
        self.assertFalse(flusher.is_alive())
        with open(self.path) as f:
            self.assertEqual(json.load(f)["models"]["claude-x"]["input"], 4)
        c.add(m(input=1), "anthropic")
        time.sleep(0.1)
        self.assertEqual(sorted(os.listdir(self.dir)), ["counts.json"])
        with open(self.path) as f:
            self.assertEqual(json.load(f)["models"]["claude-x"]["input"], 4)
        c.stop()  # idempotent
        c.start()  # a stopped store stays stopped
        self.assertIs(c._thread, flusher)

    def test_stop_without_start_still_writes_pending_counts(self):
        c = counters.Counters(self.dir)
        c.add(m(input=2), "anthropic")
        c.stop()
        with open(self.path) as f:
            self.assertEqual(json.load(f)["models"]["claude-x"]["input"], 2)

    def test_report_cost_records_meta_buckets(self):
        c = counters.Counters(self.dir)
        c.add(m("mm", cost=2.622e-06, input=3), "anthropic", True)
        b = c.snapshot()["models"]["mm"]
        self.assertEqual((b["responses"], b["cost_n"], b["cost_nusd"]), (1, 1, 2622))

    def test_report_cost_response_without_cost(self):
        c = counters.Counters(self.dir)
        c.add(m("mm", input=3), "anthropic", True)
        b = c.snapshot()["models"]["mm"]
        self.assertEqual(b["responses"], 1)
        self.assertEqual(b.get("cost_n", 0), 0)
        self.assertEqual(b.get("cost_nusd", 0), 0)

    def test_cost_ignored_without_report_cost(self):
        c = counters.Counters(self.dir)
        c.add(m("mm", cost=0.5, input=3), "anthropic")
        b = c.snapshot()["models"]["mm"]
        for k in ("responses", "cost_n", "cost_nusd"):
            self.assertNotIn(k, b)

    def test_meta_buckets_persist_and_reload(self):
        c = counters.Counters(self.dir)
        c.add(m("mm", cost=2.622e-06, input=3), "anthropic", True)
        c.flush()
        b = counters.Counters(self.dir).snapshot()["models"]["mm"]
        self.assertEqual((b["responses"], b["cost_n"], b["cost_nusd"]), (1, 1, 2622))

    def test_cost_rounding_accumulates(self):
        c = counters.Counters(self.dir)
        c.add(m("mm", cost=1.4e-9), "anthropic", True)
        c.add(m("mm", cost=2.6e-9), "anthropic", True)
        self.assertEqual(c.snapshot()["models"]["mm"]["cost_nusd"], 4)


if __name__ == "__main__":
    unittest.main()
