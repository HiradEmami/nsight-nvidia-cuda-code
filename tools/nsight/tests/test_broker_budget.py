#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""nsightbrokers.budget: a broker's cost ledger (state_dir/budget.json): what was spent, and the
admission check against the operator's cap (a job is admitted while spend is under it); the
meter a metered substrate's broker takes (the cap from the session's host record, the reading
published to meters/<name>.json); and the broker's use of it: a submit declined over the cap
registers nothing.
"""
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "libexec"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fake_substrate  # noqa: E402
from nsightbrokers import budget  # noqa: E402
from nsightbrokers.wire import BadRequest, OverBudget  # noqa: E402


class Ledger(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = Path(self._tmp.name).resolve() / "state"
        self.state.mkdir()
        self.cap = 10.0
        self.published = []

    def make(self, publish=None):
        return budget.Budget(self.state, lambda: self.cap,
                             publish or self.published.append)

    def ledger(self):
        return json.loads((self.state / "budget.json").read_text())

    def test_check_admits_under_the_cap(self):
        b = self.make()
        b.check()
        b.charge(9.99)
        b.check()  # still under: admitted, whatever the job may cost

    def test_check_declines_at_the_cap(self):
        b = self.make()
        b.charge(4.0)
        b.charge(6.0)  # exactly the cap
        with self.assertRaises(OverBudget) as cm:
            b.check()
        e = cm.exception
        self.assertIsInstance(e, BadRequest)
        self.assertEqual((e.spent_usd, e.cap_usd), (10.0, 10.0))
        self.assertEqual(str(e), "the substrate's cost budget is reached: $10.00 of $10.00 spent. "
                                 "Do not run this again unless the operator raises the budget.")

    def test_cap_zero_declines_everything(self):
        self.cap = 0.0
        b = self.make()
        with self.assertRaises(OverBudget) as cm:
            b.check()
        self.assertEqual((cm.exception.spent_usd, cm.exception.cap_usd), (0.0, 0.0))
        b.charge(1.0)  # spend already made is recorded all the same
        self.assertEqual(b.reading()["spent"], 1.0)
        with self.assertRaises(OverBudget):
            b.check()

    def test_no_cap_never_declines(self):
        self.cap = None
        b = self.make()
        b.charge(1e6)
        b.check()
        r = b.reading()
        self.assertEqual((r["cap"], r["spent"]), (None, 1e6))

    def test_charge_counts_and_is_never_declined(self):
        b = self.make()
        b.charge(7.0)
        b.charge(9.0)  # past the cap: what was spent is spent
        self.assertEqual(b.reading()["spent"], 16.0)
        self.assertEqual(self.ledger(), {"spent": 16.0})
        self.assertEqual([p["spent"] for p in self.published], [7.0, 16.0])
        with self.assertRaises(OverBudget):
            b.check()

    def test_cap_is_read_at_every_check(self):
        b = self.make()
        b.charge(10.0)
        with self.assertRaises(OverBudget):
            b.check()
        self.cap = 11.0  # the operator raises it: no restart
        b.check()
        self.assertEqual(b.reading()["cap"], 11.0)
        self.cap = None  # removed: unmetered
        b.check()

    def test_state_survives_a_new_budget_on_the_same_dir(self):
        b = self.make()
        b.charge(1.25)
        again = self.make()
        self.assertEqual(again.reading()["spent"], 1.25)
        again.charge(1.0)
        self.assertEqual(self.make().reading()["spent"], 2.25)

    def test_a_ledger_from_the_earlier_design_loads(self):
        for data in ({"spent": 2.5, "reserved": {"j0001": 4.0}},
                     {"spent": 2.5, "reserved": 4.0, "floor_usd": 1.0}):
            with self.subTest(data=data):
                (self.state / "budget.json").write_text(json.dumps(data))
                b = self.make()
                r = b.reading()
                self.assertEqual(r["spent"], 2.5)
                self.assertNotIn("reserved", r)
                b.charge(0.5)
                self.assertEqual(self.ledger(), {"spent": 3.0})  # written back without them

    def test_corrupt_ledger_starts_empty(self):
        for text in ("{not json", "[1, 2]", '{"spent": "x"}', '{"spent": -1}',
                     '{"spent": true}', '{"other": 1}', ""):
            with self.subTest(text=text):
                (self.state / "budget.json").write_text(text)
                self.assertEqual(self.make().reading()["spent"], 0.0)
        (self.state / "budget.json").unlink()
        self.assertEqual(self.make().reading()["spent"], 0.0)  # missing

    def test_a_raising_publish_does_not_break_the_ledger(self):
        def publish(reading):
            raise RuntimeError("no reader")
        b = self.make(publish)
        b.charge(0.5)
        b.charge(0.75)
        self.assertEqual(b.reading()["spent"], 1.25)
        self.assertEqual(self.ledger(), {"spent": 1.25})

    def test_a_refused_check_publishes_the_reading_a_failed_publish_lost(self):
        fail = [True]

        def publish(reading):
            if fail[0]:
                raise RuntimeError("no reader yet")
            self.published.append(reading)
        b = self.make(publish)
        b.charge(10.0)  # crosses the cap; its reading is never handed on
        self.assertEqual(self.published, [])
        fail[0] = False
        with self.assertRaises(OverBudget):
            b.check()
        self.assertEqual([(p["spent"], p["cap"]) for p in self.published], [(10.0, 10.0)])
        self.assertEqual(sorted(self.published[0]), ["as_of", "cap", "coverage", "spent", "unit"])
        fail[0] = True
        with self.assertRaises(OverBudget):  # a publish that fails again is not raised
            b.check()
        self.assertEqual(len(self.published), 1)

    def test_an_admitting_check_publishes_nothing(self):
        b = self.make()
        b.charge(9.0)
        published = len(self.published)
        b.check()
        self.cap = None
        b.check()
        self.assertEqual(len(self.published), published)

    def test_a_failed_write_rolls_the_charge_back(self):
        b = self.make()
        b.charge(1.0)
        published = len(self.published)

        def save():
            raise OSError("disk full")
        b._save = save
        with self.assertRaises(OSError):
            b.charge(0.5)
        self.assertEqual(b.spent, 1.0)
        self.assertEqual(self.ledger(), {"spent": 1.0})
        self.assertEqual(len(self.published), published)  # nothing handed on

    def test_reading_has_exactly_the_keys(self):
        r = self.make().reading()
        self.assertEqual(sorted(r), ["as_of", "cap", "coverage", "spent", "unit"])
        self.assertEqual((r["unit"], r["spent"], r["cap"], r["coverage"]),
                         ("usd", 0.0, 10.0, "complete"))
        self.assertIsInstance(r["as_of"], float)
        self.assertIsInstance(r["spent"], float)

    def test_nan_negative_and_bool_amounts_raise(self):
        b = self.make()
        for bad in (-1.0, float("nan"), float("inf"), "1", None, True):
            with self.subTest(amount=bad):
                with self.assertRaises(ValueError):
                    b.charge(bad)
        self.assertEqual(b.reading()["spent"], 0.0)
        self.assertFalse((self.state / "budget.json").exists())


class Admission(unittest.TestCase):
    """Broker._allocate on the test fake: the budget's check is part of admission."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name).resolve()
        self.broker = fake_substrate.FakeBroker("s1", base / "clone", base / "state")
        self.cap = 5.0
        self.broker.budget = budget.Budget(self.broker.state_dir, lambda: self.cap)
        self.job = {"trees": [{}], "argv": ["true"]}

    def test_refused_submit_registers_no_job_and_burns_no_number(self):
        self.broker.budget.charge(5.0)
        with self.assertRaises(OverBudget):
            self.broker._allocate(self.job)
        self.assertEqual((self.broker.jobs, self.broker.seq), ({}, 0))
        self.assertEqual(list((self.broker.state_dir / "jobs").glob("*")), [])
        self.cap = 6.0
        self.assertEqual(self.broker._allocate(self.job), "j0001")

    def test_two_submits_just_under_the_cap_admit_one_at_a_time(self):
        self.broker.budget.charge(4.99)
        go = threading.Barrier(2)
        admitted, refused = [], []

        def submit():
            go.wait()
            try:
                admitted.append(self.broker._allocate(self.job))
            except BadRequest as e:
                refused.append(e)
        threads = [threading.Thread(target=submit) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual((admitted, len(refused)), (["j0001"], 1))
        self.assertNotIsInstance(refused[0], OverBudget)  # one job at a time, not the cap
        self.assertEqual(self.broker.seq, 1)

    def test_no_budget_admits(self):
        self.broker.budget = None
        self.assertEqual(self.broker._allocate(self.job), "j0001")

    def test_a_save_that_raises_unregisters_the_job_and_restores_seq(self):
        real = self.broker.save

        def save(job_id, record):
            raise OSError("disk full")
        self.broker.save = save
        with self.assertRaises(OSError):
            self.broker._allocate(self.job)
        self.assertEqual((self.broker.jobs, self.broker.seq), ({}, 0))
        self.broker.save = real
        # not "job j0001 is still in progress"
        self.assertEqual(self.broker._allocate(self.job), "j0001")


class Meter(unittest.TestCase):
    """budget.meter: the cap from the host record, the reading published beside it."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.state = self.root / "state"
        self.state.mkdir()
        self.host = self.root / "sessions" / "s1"
        self.host.mkdir(parents=True)
        self.meters = self.host / "meters"
        self.log = []

    def make(self):
        return budget.meter(self.state, self.host / "host.json", "s1", "demo", True,
                            self.log.append)

    def write_limits(self, limits):
        (self.host / "host.json").write_text(json.dumps({"name": "s1", "mounts": [],
                                                         "limits": limits}))

    def set_cap(self, usd):
        self.write_limits({} if usd is None else {"cost_usd": {"demo": usd}})

    def notes(self, text):
        return sum(line.count(text) for line in self.log)

    def published(self):
        return json.loads((self.meters / "demo.json").read_text())

    # -- the cap ---------------------------------------------------------------------

    def test_the_cap_is_the_meters_entry_in_the_host_record_read_at_every_check(self):
        self.set_cap(1.0)
        b = self.make()
        b.charge(1.0)
        with self.assertRaises(OverBudget):
            b.check()
        self.set_cap(100.0)
        b.check()
        self.assertEqual(b.reading()["cap"], 100.0)

    def test_an_invalid_cap_keeps_the_last_good_one_and_is_noted_once_per_reason(self):
        self.set_cap(0.0)
        b = self.make()
        self.assertEqual(b.cap(), 0.0)
        for bad in ("50", -1, True):
            with self.subTest(cap=bad):
                self.set_cap(bad)
                for _ in range(2):
                    self.assertEqual(b.cap(), 0.0)
        self.assertEqual(self.notes("could not be read from the host record"), 3)
        self.assertEqual(self.notes("using the last good cap $0.00"), 3)
        self.assertEqual(self.notes("limits.cost_usd.demo: not a number"), 3)
        for broken in ({"cost_usd": "lots"}, "lots"):  # what holds the cap is not valid either
            with self.subTest(limits=broken):
                self.write_limits(broken)
                self.assertEqual(b.cap(), 0.0)

    def test_an_unreadable_record_with_no_last_good_cap_is_unmetered_and_noted_once(self):
        (self.host / "host.json").write_text("{not json")
        b = self.make()
        for _ in range(3):
            self.assertIsNone(b.cap())
        self.assertEqual(self.notes("the session is unmetered"), 1)

    def test_an_unreadable_record_keeps_the_last_good_cap(self):
        self.set_cap(2.0)
        b = self.make()
        (self.host / "host.json").unlink()
        self.assertEqual(b.cap(), 2.0)
        self.assertEqual(self.notes("using the last good cap $2.00"), 1)

    def test_a_valid_cap_again_clears_the_noted_problem(self):
        (self.host / "host.json").write_text("{not json")
        b = self.make()
        self.set_cap(100.0)
        self.assertEqual(b.cap(), 100.0)
        self.assertEqual(self.notes("read from the host record again: $100.00"), 1)
        (self.host / "host.json").write_text("{not json")
        self.assertEqual(b.cap(), 100.0)
        self.assertEqual(self.notes("could not be read from the host record"), 2)

    def test_a_cap_genuinely_absent_is_no_cap(self):
        self.set_cap(5.0)
        b = self.make()
        for limits in ({}, {"max_cycles": 3}, {"cost_usd": {"other-meter": 1.0}}):
            with self.subTest(limits=limits):
                self.write_limits(limits)
                self.assertIsNone(b.cap())
        self.assertEqual(self.notes("could not be read"), 0)

    # -- the reading -------------------------------------------------------------------

    def test_the_reading_is_published_at_start_and_on_every_change(self):
        self.meters.mkdir()
        self.set_cap(50.0)
        b = self.make()
        first = self.published()
        self.assertEqual((first["meter"], first["essential"], first["unit"], first["cap"],
                          first["spent"]), ("demo", True, "usd", 50.0, 0.0))
        for n in (1, 2):
            b.charge(0.25)
            r = self.published()
            self.assertAlmostEqual(r["spent"], 0.25 * n)
            self.assertEqual(sorted(r), ["as_of", "cap", "coverage", "essential", "meter",
                                         "spent", "unit"])
        self.assertEqual([p.name for p in self.meters.iterdir()], ["demo.json"])  # no temp

    def test_a_missing_meters_dir_is_noted_once_and_never_made(self):
        b = self.make()
        for _ in range(3):
            b.charge(0.1)
        self.assertFalse(self.meters.exists())  # the launcher's to make, never the broker's
        self.assertEqual(self.notes("cannot publish the cost reading"), 1)
        self.assertAlmostEqual(json.loads((self.state / "budget.json").read_text())["spent"],
                               0.3)

    @unittest.skipIf(os.geteuid() == 0, "root writes a read-only directory")
    def test_a_read_only_meters_dir_keeps_the_last_reading(self):
        self.meters.mkdir()
        b = self.make()
        self.meters.chmod(0o500)
        self.addCleanup(self.meters.chmod, 0o700)
        before = self.published()
        for _ in range(3):
            b.charge(0.1)
        self.assertEqual(self.published(), before)
        self.assertEqual(self.notes("cannot publish the cost reading"), 1)
        self.assertEqual([p.name for p in self.meters.iterdir()], ["demo.json"])

    def test_a_symlinked_meters_dir_is_not_written_through(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        self.meters.symlink_to(elsewhere)
        self.make().charge(0.1)
        self.assertEqual(list(elsewhere.iterdir()), [])
        self.assertEqual(self.notes("cannot publish the cost reading"), 1)

    def test_a_log_that_cannot_be_written_breaks_nothing(self):
        def note(text):
            raise OSError("log gone")
        b = budget.meter(self.state, self.host / "host.json", "s1", "demo", False, note)
        b.charge(0.1)
        (self.host / "host.json").write_text("{not json")
        self.assertIsNone(b.cap())

    def test_checks_and_charges_on_many_threads_keep_the_reading_equal_to_the_ledger(self):
        self.meters.mkdir()
        b = self.make()
        lock, errors = threading.Lock(), []

        def admit():  # as the broker's _allocate: its lock held around check
            try:
                for _ in range(50):
                    with lock:
                        b.check()
                    b.charge(0.005)
                    b.reading()
            except Exception as e:
                errors.append(e)
        threads = [threading.Thread(target=admit, daemon=True) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        self.assertFalse([t for t in threads if t.is_alive()], "deadlocked")
        self.assertEqual(errors, [])
        self.assertAlmostEqual(self.published()["spent"],
                               json.loads((self.state / "budget.json").read_text())["spent"])


if __name__ == "__main__":
    unittest.main()
