#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Stopping and restarting the Modal broker: no Sandbox is left running (and billing) with no one
to collect it.
"""
import json
import sys
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path[:0] = [str(HERE), str(HERE.parent / "host"), str(REPO / "libexec")]
import nsight_jobs  # noqa: E402
import modal_fakes  # noqa: E402
from test_modal_run import JobBase  # noqa: E402


class Reap(JobBase):
    def sandbox(self, **tags):
        import modal
        return modal.Sandbox.create(tags=dict({"nsight-session": "s1"}, **tags))

    def unfinished(self, job_id="j0003", handle=None):
        (self.state / "jobs").mkdir(exist_ok=True)
        record = {"id": job_id, "state": "running", "request": {}, "submitted": 1.0}
        if handle:
            record["handle"] = handle
        (self.state / "jobs" / (job_id + ".json")).write_text(json.dumps(record))

    def wait_for(self, kind):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not self.sandboxes_of(kind):
            time.sleep(0.05)
        self.assertTrue(self.sandboxes_of(kind), "no %s Sandbox started" % kind)
        return self.sandboxes_of(kind)[0]


class Restart(Reap):
    """A broker that starts stops the Sandbox each unfinished record names (its handle), and
    finishes the job as stopped."""

    def test_an_unfinished_jobs_sandbox_is_cancelled_and_the_job_finished_as_stopped(self):
        sb = self.sandbox(**{"nsight-job": "j0003"})
        self.unfinished(handle=self.sub.handle(sb.object_id, "run", "l4", time.time()))
        broker = self.make_broker()
        self.assertTrue(sb.terminated.is_set())
        r = broker.handle({"op": "wait", "id": "j0003", "timeout_s": 1})
        self.assertEqual((r["summary"]["outcome"], r["summary"]["cause"]),
                         (nsight_jobs.INFRA_FAILURE, nsight_jobs.CAUSE_BROKER_STOPPING))
        self.assertNotIn("left", broker.load("j0003"))

    def test_starting_asks_modal_only_about_what_the_records_name(self):
        self.sandbox(**{"nsight-kind": "build"})  # not in any record: left alone
        sb = self.sandbox()
        self.unfinished(handle=self.sub.handle(sb.object_id, "build", "-", time.time()))
        self.unfinished("j0004")
        before = len(self.modal.calls)
        self.make_broker()
        asked = [(n, kw.get("id")) for n, kw in self.modal.calls[before:]
                 if n.startswith("Sandbox.")]
        self.assertEqual(asked, [("Sandbox.from_id", sb.object_id),
                                 ("Sandbox.terminate", sb.object_id)])

    def test_a_sandbox_that_cannot_be_cancelled_is_left_on_the_record(self):
        sb = self.sandbox()
        handle = self.sub.handle(sb.object_id, "run", "l4", time.time())
        self.unfinished(handle=handle)
        self.modal.fail["Sandbox.terminate"] = modal_fakes.Error("network down")
        broker = self.make_broker()
        self.assertTrue(broker.load("j0003")["left"])
        self.assertIn("network down", self.note_text())
        # the next job asks again; while it still fails the job is refused, naming what to do
        with self.assertRaises(self.BadRequest) as e:
            broker.handle(self.job())
        self.assertIn("bills until its own timeout", str(e.exception))
        self.assertIn(sb.object_id, str(e.exception))
        del self.modal.fail["Sandbox.terminate"]
        self.assertEqual(self.submit_and_wait()["outcome"], nsight_jobs.OK)

    def test_a_cancel_modal_does_not_answer_does_not_hold_the_start(self):
        from unittest import mock
        sb = self.sandbox()
        self.unfinished(handle=self.sub.handle(sb.object_id, "run", "l4", time.time()))
        hung, answered = threading.Event(), threading.Event()
        self.addCleanup(hung.set)

        def cancel(sandbox_id):
            hung.wait(60)
            answered.set()
        self.transport.cancel = cancel
        with mock.patch.object(self.sub, "CANCEL_WAIT_S", 0.2):
            broker = self.make_broker()
        self.assertFalse(answered.is_set())  # the broker started while the cancel still hung
        self.assertTrue(broker.load("j0003")["left"])
        self.assertIn("did not answer the cancel of the Sandbox %s" % sb.object_id,
                      self.note_text())

    def test_a_finished_record_is_left_alone(self):
        sb = self.sandbox()
        (self.state / "jobs").mkdir(exist_ok=True)
        (self.state / "jobs" / "j0002.json").write_text(json.dumps(
            {"id": "j0002", "state": "finished",
             "handle": self.sub.handle(sb.object_id, "run", "l4", 1),
             "summary": {"id": "j0002", "outcome": "ok", "exit_code": 0, "files": []}}))
        broker = self.make_broker()
        self.assertFalse(sb.terminated.is_set())
        r = broker.handle({"op": "wait", "id": "j0002", "timeout_s": 1})
        self.assertEqual(r["summary"]["outcome"], "ok")


class Stopping(Reap):
    def test_close_stops_the_running_jobs_sandbox_and_finishes_the_job(self):
        self.modal.hang_exec = "runtime/run"
        answer = self.broker.handle(self.job())
        job_sandbox = self.wait_for("job")
        self.broker.close()
        self.assertTrue(job_sandbox.terminated.is_set())
        r = self.broker.handle({"op": "wait", "id": answer["id"], "timeout_s": 5})
        self.assertEqual(r["summary"]["cause"], nsight_jobs.CAUSE_BROKER_STOPPING)

    def test_close_stops_a_build_sandbox_too_and_finishes_the_job(self):
        self.modal.hang_exec = "runtime/compile"
        answer = self.broker.handle(self.job())
        build_sandbox = self.wait_for("build")
        deadline = time.monotonic() + 20
        while (time.monotonic() < deadline and not (self.broker.load(answer["id"]).get("handle")
                                                    or "").startswith(build_sandbox.object_id)):
            time.sleep(0.05)
        self.assertTrue(self.broker.load(answer["id"])["handle"].startswith(
            build_sandbox.object_id + "/build/"))
        self.broker.close()
        self.assertTrue(build_sandbox.terminated.is_set())
        r = self.broker.handle({"op": "wait", "id": answer["id"], "timeout_s": 5})
        self.assertEqual(r["summary"]["cause"], nsight_jobs.CAUSE_BROKER_STOPPING)
        self.assertIn("stopping", r["summary"]["reason"])

    def test_a_sandbox_that_starts_while_the_broker_stops_is_stopped_at_once(self):
        self.modal.create_gate = threading.Event()
        self.addCleanup(self.modal.create_gate.set)
        answer = self.broker.handle(self.job())
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not self.modal.names("Sandbox.create")[1:]:
            time.sleep(0.05)
        self.broker.closing.set()  # the broker stops before Modal answers
        self.modal.create_gate.set()
        r = self.broker.handle({"op": "wait", "id": answer["id"], "timeout_s": 30})
        self.assertEqual(r["summary"]["cause"], nsight_jobs.CAUSE_BROKER_STOPPING)
        self.assertTrue(all(s.terminated.is_set() for s in self.modal.sandboxes.values()))
        self.assertEqual([c for c in self.modal.names("Sandbox.exec")
                          if "runtime/compile" in " ".join(c["argv"])], [])

    def test_a_broker_that_is_stopping_starts_no_job(self):
        self.broker.closing.set()
        with self.assertRaises(self.BadRequest) as e:
            self.broker.handle(self.job())
        self.assertIn("the broker is stopping", str(e.exception))

    def test_every_sandbox_of_a_job_carries_the_sessions_tags(self):
        self.submit_and_wait()
        for kind in ("build", "job"):
            (sb,) = self.sandboxes_of(kind)
            self.assertEqual(sb.tags, {"nsight-kind": kind, "nsight-session": "s1",
                                       "nsight-job": "j0001"})

    def test_a_cancel_modal_refuses_is_noted_and_close_still_returns(self):
        from nsight_modal import sdk
        self.modal.hang_exec = "runtime/run"
        self.broker.handle(self.job())
        self.wait_for("job")

        def refuse(sandbox_id):
            raise sdk.ModalError("cannot cancel")
        self.transport.cancel = refuse
        self.broker.close()  # the phase's own stop flag still ends the job
        self.assertIn("cannot cancel", self.note_text())


if __name__ == "__main__":
    unittest.main()
