#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Broker.reconcile: what a broker does at start with the job records its dead predecessor left.
An unfinished job has what its phase started stopped (substrate.cancel of its handle) and is
finished as stopped by the broker; a finished job whose phase left its resources has them
removed; a record that cannot be settled is stuck, and never stops the broker starting.

Run: uv run python -m unittest tests.test_broker_reap
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "libexec"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import nsight_jobs  # noqa: E402
import fake_substrate  # noqa: E402
from nsightbrokers import budget  # noqa: E402


class Reaping(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        (self.root / "clone").mkdir()
        self.state = self.root / "state"
        (self.state / "jobs").mkdir(parents=True)
        self.cancelled, self.notes = [], []

    def record(self, name, **fields):
        (self.state / "jobs" / (name + ".json")).write_text(json.dumps(dict({"id": name},
                                                                              **fields)))

    def read(self, name):
        return json.loads((self.state / "jobs" / (name + ".json")).read_text())

    def start(self, gone=lambda handle: True, cost=0.0):
        """A broker started over the records; cancel answers gone(handle)."""
        real, real_cost = fake_substrate.Fake.cancel, fake_substrate.Fake.unfinished_cost
        fake_substrate.Fake.cancel = lambda _, handle: (self.cancelled.append(handle),
                                                        gone(handle))[1]
        fake_substrate.Fake.unfinished_cost = lambda _, record, cancelled: cost
        self.addCleanup(setattr, fake_substrate.Fake, "cancel", real)
        self.addCleanup(setattr, fake_substrate.Fake, "unfinished_cost", real_cost)
        return fake_substrate.FakeBroker("s1", self.root / "clone", self.state)

    def test_an_unfinished_job_is_stopped_and_finished_as_stopped(self):
        self.record("j0001", state="running", handle="j0001-run", summary=None)
        (self.state / "scratch" / "j0001").mkdir(parents=True)
        broker = self.start()
        self.assertEqual(self.cancelled, ["j0001-run"])
        summary = self.read("j0001")["summary"]
        self.assertEqual((summary["outcome"], summary["cause"], summary["exit_code"]),
                         (nsight_jobs.INFRA_FAILURE, nsight_jobs.CAUSE_BROKER_STOPPING,
                          nsight_jobs.EXIT_INFRA))
        self.assertFalse((self.state / "scratch" / "j0001").exists())
        self.assertNotIn("left", self.read("j0001"))
        self.assertEqual(broker.seq, 1)  # its id is never given to another job

    def test_a_job_with_no_handle_never_started_anything_and_is_finished(self):
        self.record("j0001", state="submitted", summary=None)
        self.start()
        self.assertEqual(self.cancelled, [])
        self.assertEqual(self.read("j0001")["summary"]["cause"], nsight_jobs.CAUSE_BROKER_STOPPING)

    def test_what_cannot_be_stopped_is_stuck_and_tried_again_at_the_next_start(self):
        self.record("j0001", state="running", handle="h", summary=None)
        self.start(gone=lambda handle: False)
        record = self.read("j0001")
        self.assertTrue(record["left"])
        self.assertIsNotNone(record["summary"])
        self.start()
        self.assertNotIn("left", self.read("j0001"))

    def test_a_finished_job_is_left_alone(self):
        summary = {"id": "j0001", "outcome": "ok", "exit_code": 0}
        self.record("j0001", state="finished", handle="h", summary=summary)
        self.start()
        self.assertEqual(self.cancelled, [])
        self.assertEqual(self.read("j0001")["summary"], summary)

    def test_a_metered_substrate_charges_what_the_dead_job_cost(self):
        self.record("j0001", state="running", handle="h", summary=None)
        ledger = budget.Budget(self.state, lambda: None)
        real = fake_substrate.Broker.__init__

        def with_budget(broker, *args, **kw):
            kw["budget"] = ledger
            real(broker, *args, **kw)
        fake_substrate.Broker.__init__ = with_budget
        self.addCleanup(setattr, fake_substrate.Broker, "__init__", real)
        self.start(cost=2.5)
        self.assertEqual(ledger.spent, 2.5)

    def test_a_garbled_record_is_noted_and_never_stops_the_rest(self):
        (self.state / "jobs" / "j0001.json").write_text("{garbled")
        self.record("j0002", state="running", handle="h", summary=None)
        broker = self.start()
        self.assertEqual(broker.reconcile(), {"j0001"})
        self.assertEqual(self.read("j0002")["summary"]["cause"], nsight_jobs.CAUSE_BROKER_STOPPING)

    def test_a_broker_settling_after_bind_refuses_jobs_until_it_is_done(self):
        self.record("j0001", state="running", handle="h", summary=None)
        gate, real = __import__("threading").Event(), fake_substrate.Fake.cancel
        fake_substrate.Fake.cancel = lambda _, handle: gate.wait(10)
        self.addCleanup(setattr, fake_substrate.Fake, "cancel", real)
        broker = fake_substrate.Broker(fake_substrate.Fake(self.state), "s1", self.root / "clone",
                                       self.state, self.state / "environment.json")
        broker.settle_in_background()
        with self.assertRaisesRegex(fake_substrate.BadRequest, "still settling"):
            broker.submit({"op": "submit", "trees": [{}], "run": {"shell": "true"}})
        # A wait for the job the dead broker left waits for the settle, then has its summary.
        answer = []
        waiter = __import__("threading").Thread(
            target=lambda: answer.append(broker.wait({"id": "j0001", "timeout_s": 10})))
        waiter.start()
        gate.set()
        waiter.join(10)
        self.assertTrue(broker.settled.is_set())
        self.assertEqual(answer[0]["summary"]["cause"], nsight_jobs.CAUSE_BROKER_STOPPING)
        self.assertEqual(self.read("j0001")["summary"]["cause"], nsight_jobs.CAUSE_BROKER_STOPPING)

if __name__ == "__main__":
    unittest.main()
