#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Modal broker's cost budget (the `modal` meter, nsightbrokers.budget.meter): a job is admitted
while what the session spent is under the operator's cap in the session's host record; each
phase is charged what its Sandbox cost when it ends, the pin's Sandbox is charged, never
declined, and a restarted broker charges what a dead broker's Sandbox cost.
"""
import json
import os
import re
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path[:0] = [str(HERE), str(HERE.parent / "host"), str(REPO / "libexec")]
import nsight_jobs  # noqa: E402
import modal_fakes  # noqa: E402
from test_modal_broker import Base  # noqa: E402
from test_modal_run import JobBase  # noqa: E402

L4 = 0.000222  # the L4's list price per second (sdk.GPUS)


def total(summary):
    return sum(summary["job"]["cost_usd_estimate"].values())


class Capped:
    """Helpers for the session's host record (where the operator's cap is) and the ledger."""

    def set_cap(self, usd):
        limits = {} if usd is None else {"cost_usd": {"modal": usd}}
        (self.home / "host.json").write_text(json.dumps({"name": "s1", "mounts": [],
                                                         "limits": limits}))

    def reading(self, broker=None):
        return (broker or self.broker).budget.reading()

    def ledger(self):
        return json.loads((self.state / "budget.json").read_text())

    def billed(self, seconds):
        """Every GPU Sandbox the fake runs bills `seconds`."""
        from nsight_modal import sdk
        real = sdk.ModalSdk.run

        def run(self_, *a, **kw):
            ran = real(self_, *a, **kw)
            ran.billed_s = seconds
            return ran
        return mock.patch.object(sdk.ModalSdk, "run", run)


class GuideFigures(unittest.TestCase):
    """docs/guide/modal.md's figures for what one Modal job can cost are what the substrate's
    pricing gives, with the Sandbox sizes at their defaults."""

    def test_the_guide_job_costs_are_the_sandboxes_lifetimes(self):
        from nsight_modal import sdk, substrate
        text = (REPO / "docs" / "guide" / "modal.md").read_text()
        rows = re.findall(r"^\| `([\w-]+)` \| \$([\d.]+) \| \$([\d.]+) \|$", text, re.M)
        self.assertEqual(sorted(g for g, _, _ in rows), sorted(sdk.GPUS),
                         "the guide's per-GPU job costs are not where this test reads")
        self.assertIn("| build | 7,800 s (125 min + 5 min) |", text)
        self.assertEqual(substrate.lifetime_s("build", {}), 7800)
        self.assertEqual(sdk.MAX_TIME_MIN, 24 * 60)
        if "NSIGHT_MODAL_DEFAULT_TIME_MIN" not in os.environ:
            self.assertEqual(substrate.DEFAULT_TIME_MIN, 60)
        sizes = {k: v for k, v in os.environ.items() if not k.startswith("NSIGHT_MODAL_")}
        with mock.patch.dict(os.environ, sizes, clear=True):
            for gpu, default, longest in rows:
                priced = [substrate.price("build", None, substrate.lifetime_s("build", {}))
                          + substrate.price("run", gpu, substrate.lifetime_s(
                              "run", {"time_min": time_min}))
                          for time_min in (60, 10 ** 6)]  # more than the maximum: the maximum
                self.assertEqual([float(default), float(longest)],
                                 [round(p, 2) for p in priced], gpu)


class Admission(Capped, JobBase):
    def test_a_job_under_the_cap_runs_and_is_charged_what_its_sandboxes_cost(self):
        self.set_cap(100.0)
        spent = self.reading()["spent"]
        with self.billed(100.0):
            summary = self.submit_and_wait()
        self.assertEqual(summary["exit_code"], 0, summary)
        self.assertGreater(summary["job"]["cost_usd_estimate"]["run"], 0)
        r = self.reading()
        self.assertAlmostEqual(r["spent"], spent + total(summary), places=3)
        self.assertEqual(r["cap"], 100.0)
        self.assertEqual(sorted(self.ledger()), ["spent"])

    def test_the_job_that_crosses_the_cap_finishes_and_the_next_is_declined(self):
        from nsightbrokers.wire import OverBudget
        spent = self.reading()["spent"]
        cap = spent + 0.001  # under the cap: admitted, whatever the job may cost
        self.set_cap(cap)
        with self.billed(100.0):
            summary = self.submit_and_wait()
        self.assertEqual(summary["outcome"], nsight_jobs.OK, summary)
        now = self.reading()["spent"]
        self.assertGreater(now, cap)  # it crossed, and was charged all of it
        before = len(self.modal.sandboxes)
        with self.assertRaises(OverBudget) as e:
            self.broker.handle(self.job())
        self.assertEqual(str(e.exception),
                         "the substrate's cost budget is reached: $%.2f of $%.2f spent. Do not run "
                         "this again unless the operator raises the budget." % (now, cap))
        self.assertEqual(len(self.modal.sandboxes), before)  # no Sandbox was asked for
        self.assertEqual(list(self.broker.jobs), ["j0001"])

    def test_cap_zero_declines_every_job(self):
        from nsightbrokers.wire import OverBudget
        self.set_cap(0.0)
        before = len(self.modal.sandboxes)
        for _ in range(2):
            with self.assertRaises(OverBudget):
                self.broker.handle(self.job())
        self.assertEqual(len(self.modal.sandboxes), before)
        self.assertEqual(self.broker.jobs, {})
        self.assertFalse(list((self.state / "jobs").glob("j*.json")))

    def test_a_failed_job_is_charged_too(self):
        self.set_cap(100.0)
        spent = self.reading()["spent"]
        real = self.modal.hit

        def hit(what, **kw):
            if what == "Sandbox.create" and kw.get("gpu"):
                raise modal_fakes.ResourceExhaustedError("no GPU")
            return real(what, **kw)
        self.modal.hit = hit
        summary = self.submit_and_wait()
        self.assertEqual(summary["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertEqual(sorted(summary["job"]["cost_usd_estimate"]), ["build"])
        self.assertAlmostEqual(self.reading()["spent"], spent + total(summary), places=3)

    def test_cap_raised_in_host_json_admits_without_restart(self):
        from nsightbrokers.wire import OverBudget
        self.set_cap(0.0)
        with self.assertRaises(OverBudget):
            self.broker.handle(self.job())
        self.set_cap(100.0)
        self.submit_and_wait()

    def test_no_cap_in_host_json_still_records_spend(self):
        for record in (None, "absent", "garbled"):
            with self.subTest(record=record):
                if record == "absent":
                    (self.home / "host.json").unlink(missing_ok=True)
                elif record == "garbled":
                    (self.home / "host.json").write_text("{not json")
                else:
                    self.set_cap(None)
                spent = self.reading()["spent"]
                with self.billed(100.0):
                    summary = self.submit_and_wait(time_min=99999)
                r = self.reading()
                self.assertIsNone(r["cap"])
                self.assertAlmostEqual(r["spent"], spent + total(summary), places=3)

    def test_a_sandbox_that_would_not_stop_is_charged_to_its_own_timeout_once(self):
        from nsight_modal import sdk, substrate
        self.set_cap(1000.0)
        spent = self.reading()["spent"]
        self.modal.fail["Sandbox.terminate"] = modal_fakes.Error("network down")
        with mock.patch.object(sdk, "TERMINATE_BACKOFF_S", 0):
            summary = self.submit_and_wait()
        self.assertEqual(sorted(summary["job"]["unstopped_sandboxes"]), ["build", "run"])
        build = substrate.price("build", None, substrate.COMPILE_WAIT_S + sdk.SANDBOX_SLACK_S)
        gpu = substrate.price("run", "l4", 60 * 60 + substrate.SETUP_ALLOWANCE_S
                              + sdk.SANDBOX_SLACK_S)
        self.assertEqual(summary["job"]["cost_usd_estimate"],
                         {"build": round(build, 4), "run": round(gpu, 4)})
        self.assertAlmostEqual(self.reading()["spent"], spent + build + gpu)


class PinCharge(Capped, Base):
    def tools_billed(self, seconds):
        """The pin's tools Sandbox lives `seconds`."""
        from nsight_modal import sdk
        real = sdk.ModalSdk.add_tools

        def add_tools(self_, *a, **kw):
            ran = real(self_, *a, **kw)
            ran.billed_s = seconds
            return ran
        return mock.patch.object(sdk.ModalSdk, "add_tools", add_tools)

    def test_pin_cost_is_charged_never_declined(self):
        from nsight_modal import sdk, substrate
        self.set_cap(0.0)  # nothing left: a pin is still never declined
        with self.tools_billed(30.0):
            self.assertEqual(self.pin_done()["state"], "pinned")
        self.assertAlmostEqual(self.reading()["spent"], substrate.sandbox_cost(
            30.0, sdk.TOOLS_CPUS, sdk.TOOLS_MEM_MB, 0))

    def test_a_tools_sandbox_that_would_not_stop_is_charged_to_its_timeout(self):
        from nsight_modal import sdk, substrate
        self.modal.fail["Sandbox.terminate"] = modal_fakes.Error("network down")
        with mock.patch.object(sdk, "TERMINATE_BACKOFF_S", 0):
            self.pin_done()
        self.assertAlmostEqual(self.reading()["spent"], substrate.sandbox_cost(
            sdk.TOOLS_WAIT_S + sdk.SANDBOX_SLACK_S, sdk.TOOLS_CPUS, sdk.TOOLS_MEM_MB, 0))

    def test_a_pin_that_takes_spend_to_the_cap_declines_every_job(self):
        from nsightbrokers.wire import OverBudget
        self.set_cap(0.00001)
        with self.tools_billed(30.0):
            self.pin_done()
        spent = self.reading()["spent"]
        self.assertGreaterEqual(spent, 0.00001)
        for _ in range(2):
            with self.assertRaises(OverBudget) as e:
                self.broker.handle(self.job())
            self.assertEqual((e.exception.spent_usd, e.exception.cap_usd), (spent, 0.00001))
        self.assertEqual(self.broker.jobs, {})


class Published(Capped, JobBase):
    """The reading at <the host record's directory>/meters/modal.json, which the launcher mounts
    read-only into the agent's pod."""

    def test_the_reading_is_published_at_start_and_equals_spend_after_a_job(self):
        meters = self.home / "meters"
        meters.mkdir()
        self.set_cap(100.0)
        self.broker = self.make_broker()
        first = json.loads((meters / "modal.json").read_text())
        self.assertEqual((first["meter"], first["essential"], first["cap"]), ("modal", True, 100.0))
        self.submit_and_wait()
        r, spend = json.loads((meters / "modal.json").read_text()), self.reading()
        for key in ("spent", "cap", "coverage", "unit"):
            self.assertEqual(r[key], spend[key], key)
        self.assertGreater(r["spent"], 0)


class Restart(Capped, JobBase):
    """A restarted broker cancels the Sandbox an unfinished record names and charges it: from
    when it started until the cancel, or to its own timeout when the cancel failed."""

    def left(self, phase="run", ago=100.0, time_min=None, job_id="j0009"):
        """An unfinished record whose `phase` started a live Sandbox `ago` seconds since."""
        import modal
        sb = modal.Sandbox.create(tags={"nsight-session": "s1", "nsight-job": job_id})
        (self.state / "jobs" / ("%s.json" % job_id)).write_text(json.dumps(
            {"id": job_id, "state": "running", "request": {"argv": ["./k"], "time_min": time_min},
             "submitted": 1.0, "handle": self.sub.handle(sb.object_id, phase,
                                                         "l4" if phase == "run" else "-",
                                                         time.time() - ago)}))
        return sb

    def charged_on_restart(self):
        spent = self.reading()["spent"]
        self.broker = self.make_broker()
        return self.reading()["spent"] - spent

    def test_a_cancelled_sandbox_is_charged_until_the_cancel(self):
        sb = self.left(ago=100.0)
        charged = self.charged_on_restart()
        self.assertTrue(sb.terminated.is_set())
        self.assertAlmostEqual(charged, self.sub.price("run", "l4", 100.0), delta=0.002)
        done = self.broker.handle({"op": "wait", "id": "j0009", "timeout_s": 1})
        self.assertEqual(done["summary"]["cause"], nsight_jobs.CAUSE_BROKER_STOPPING)

    def test_a_sandbox_the_cancel_could_not_stop_is_charged_its_whole_life(self):
        from nsight_modal import sdk
        self.left(ago=100.0, time_min=10)
        self.modal.fail["Sandbox.terminate"] = modal_fakes.Error("network down")
        charged = self.charged_on_restart()
        life = 10 * 60 + self.sub.SETUP_ALLOWANCE_S + sdk.SANDBOX_SLACK_S
        self.assertAlmostEqual(charged, self.sub.price("run", "l4", life))
        self.assertTrue(self.broker.load("j0009")["left"])

    def test_a_build_sandbox_is_charged_at_the_build_rate_and_never_past_its_life(self):
        from nsight_modal import sdk
        self.left(phase="build", ago=1e7)
        charged = self.charged_on_restart()
        self.assertAlmostEqual(charged, self.sub.price(
            "build", None, self.sub.COMPILE_WAIT_S + sdk.SANDBOX_SLACK_S))

    def test_a_record_is_charged_once(self):
        self.left()
        self.assertGreater(self.charged_on_restart(), 0)
        self.assertEqual(self.charged_on_restart(), 0)

    def test_a_record_without_a_usable_handle_charges_nothing(self):
        for n, handle in enumerate((None, "sb-1", "sb-1/run/l4/x", 7, "sb-1/other/l4/1")):
            job_id = "j%04d" % (9 + n)
            record = {"id": job_id, "state": "running", "request": {}, "submitted": 1.0}
            if handle is not None:
                record["handle"] = handle
            (self.state / "jobs" / ("%s.json" % job_id)).write_text(json.dumps(record))
        self.assertEqual(self.charged_on_restart(), 0)

    def test_a_dead_brokers_job_is_stopped_by_the_next_one_and_charged(self):
        from nsightbrokers.budget import Budget
        self.modal.hang_exec = "runtime/run"
        answer = self.broker.handle(self.job())
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and "/run/" not in (
                self.broker.load(answer["id"]).get("handle") or ""):
            time.sleep(0.05)
        (job_box,) = self.sandboxes_of("job")
        # the broker dies: nothing it does from here reaches the session's ledger, its job
        # records or its audit log, as a dead process writes nothing
        old, dead = self.broker, self.root / "dead"
        dead.mkdir()
        old.budget = Budget(dead, cap=lambda: None)
        old.save = lambda job_id, record: None
        old.audit = lambda event: None
        spent = self.ledger()["spent"]
        self.broker = self.make_broker()
        self.assertTrue(job_box.terminated.is_set())
        self.assertGreater(self.ledger()["spent"], spent)
        done = self.broker.handle({"op": "wait", "id": answer["id"], "timeout_s": 1})
        self.assertEqual(done["summary"]["cause"], nsight_jobs.CAUSE_BROKER_STOPPING)

if __name__ == "__main__":
    unittest.main()
