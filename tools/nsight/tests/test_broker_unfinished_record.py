#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""What the broker writes into the agent's clone for a job that did not run to its end: the
job's record, at a path the agent can predict (job ids are sequential). A symlink planted
there, even a dangling one, never makes the host write where it points; a job that never ran
writes nothing. On the fake substrate, whose run phase leaves part of its record and fails.

Run: uv run python -m unittest tests.test_broker_unfinished_record
"""
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "libexec"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import nsight_jobs  # noqa: E402
import fake_substrate  # noqa: E402
from nsightbrokers import request as job_request  # noqa: E402
from nsightbrokers.substrate import PhaseResult  # noqa: E402

GIT_ENV = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")


def partial_run(phase):
    """A run phase that leaves part of its record and fails on its node."""
    rec = phase.results / phase.out / nsight_jobs.JOB_DIR / phase.job_id / "runs" / "tree" / "r1"
    rec.mkdir(parents=True)
    (rec / "log").write_text("partial\n")
    return PhaseResult(cause=nsight_jobs.CAUSE_INFRA, reason="the node failed")


class UnfinishedRecord(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.home = self.base / "home"
        self.clone = self.home / ".nsight-sessions" / "evil-evil-sess"
        self.clone.mkdir(parents=True)
        for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "init"]):
            subprocess.run(["git", "-C", str(self.clone), "-c", "user.email=t@t",
                            "-c", "user.name=t"] + args, check=True, env=GIT_ENV)
        (self.clone / "k.cu").write_text("kernel\n")
        self.broker = fake_substrate.FakeBroker("evil-evil-sess", self.clone,
                                                self.base / "state")
        self.addCleanup(self.broker.close)
        self.broker.substrate.phase = partial_run
        deadline = time.monotonic() + 10
        while self.broker.pin({"gpu": "gb10"})["state"] != "pinned":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)

    def run_one(self, job_id="j0001", inputs=()):
        job = job_request.check_request({"trees": [{}], "run": {"argv": ["true"]}}, self.clone)
        job["inputs"] = list(inputs)  # past the request's check, as a staging failure needs
        self.broker.jobs[job_id] = {"state": "submitted", "done": threading.Event(),
                                    "summary": None, "submitted": 0}
        self.broker.run_job(job_id, job, self.broker.pinned(), {})
        return self.broker.jobs[job_id]["summary"]

    def test_a_dangling_link_at_the_record_creates_nothing_outside(self):
        rec = self.clone / "out" / ".nsight-job" / "j0001" / "runs" / "tree" / "r1"
        rec.mkdir(parents=True)
        os.symlink("../../../../../../../../.zshenv", rec / "log")
        summary = self.run_one()
        self.assertEqual(summary["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertFalse((self.home / ".zshenv").exists())
        self.assertFalse((rec / "log").is_symlink())
        self.assertEqual((rec / "log").read_text(), "partial\n")

    def test_a_job_that_never_ran_writes_nothing_into_the_clone(self):
        summary = self.run_one(inputs=["nope\ntouch %s/PWNED" % self.base])
        self.assertEqual((summary["outcome"], summary["exit_code"]),
                         (nsight_jobs.REJECTED, nsight_jobs.EXIT_REJECTED))
        self.assertIn("could not be staged", summary["reason"])
        self.assertEqual(summary["files"], [])
        self.assertFalse((self.clone / "out").exists())
        self.assertFalse((self.base / "PWNED").exists())

    def test_a_symlinked_record_dir(self):
        victim = self.base / "victim"
        victim.mkdir()
        (self.clone / "out" / ".nsight-job").mkdir(parents=True)
        os.symlink(victim, self.clone / "out" / ".nsight-job" / "j0001")
        summary = self.run_one()
        self.assertEqual(summary["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("the job's results were not copied back", summary["reason"])
        self.assertEqual(list(victim.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
