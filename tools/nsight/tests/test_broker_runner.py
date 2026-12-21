#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The broker's job runner beyond what the fake's plain runs exercise: a kept build the
substrate lost (BuildGone: forgotten, the job run again once), a pinned image gone (PinGone:
the pin is marked gone, later jobs are refused), a phase that cannot be removed (left), and the
three stores' plans (nsightbrokers.store).

Run: uv run python -m unittest tests.test_broker_runner
"""
import json
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path

from tests.helpers import git

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "libexec"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import nsight_jobs  # noqa: E402
import fake_substrate  # noqa: E402
from nsightbrokers import store  # noqa: E402
from nsightbrokers.substrate import BuildGone, PhaseResult, PinGone  # noqa: E402
from nsightbrokers.wire import BadRequest  # noqa: E402
from nsightbrokers.broker import forget_main  # noqa: E402
from unittest import mock  # noqa: E402


class Runner(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.clone = self.base / "clone"
        self.clone.mkdir()
        git(self.clone, "init", "-q")
        (self.clone / "a.txt").write_text("a\n")
        self.broker = fake_substrate.FakeBroker("s1", self.clone, self.base / "state")
        self.addCleanup(self.broker.close)
        self.fake = self.broker.substrate
        deadline = time.monotonic() + 10
        while self.broker.pin({"gpu": "gb10"})["state"] != "pinned":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)

    def run_job(self, **request):
        job_id = self.broker.submit(dict({"op": "submit", "trees": [{}], "build": "true",
                                          "run": {"shell": "true"}}, **request))
        return self.broker.wait({"id": job_id, "timeout_s": 30})["summary"]

    def test_a_lost_kept_build_is_forgotten_and_the_job_runs_again_once(self):
        self.run_job()
        kept = list(self.fake.builds.index.load())
        real, runs = self.fake.phase, []

        def phase(p):
            runs.append(p.name)
            if p.name == "run" and runs.count("run") == 1:
                raise BuildGone(p.trees, "the kept build is gone")
            return real(p)
        self.fake.phase = phase
        summary = self.run_job()
        self.assertEqual(summary["outcome"], nsight_jobs.OK, summary)
        self.assertEqual(runs, ["run", "build", "run"])  # forgotten, so built again
        self.assertEqual(list(self.fake.builds.index.load()), kept)

    def test_a_build_lost_twice_fails_the_job(self):
        def phase(p):
            raise BuildGone(p.trees, "gone")
        self.fake.phase = phase
        summary = self.run_job()
        self.assertEqual((summary["cause"], summary["reason"]),
                         (nsight_jobs.CAUSE_INFRA, "the substrate lost the job's kept builds twice"))

    def test_a_gone_pin_refuses_every_job_until_the_agent_pins_again(self):
        def phase(p):
            raise PinGone("the job environment image is gone from the substrate")
        self.fake.phase = phase
        summary = self.run_job()
        self.assertEqual(summary["cause"], nsight_jobs.CAUSE_INFRA)
        self.assertIn("run nsight-run pin --kind fake gb10 again", summary["reason"])
        with self.assertRaisesRegex(BadRequest, "is gone from the substrate; run nsight-run pin"):
            self.broker.submit({"op": "submit", "trees": [{}], "run": {"shell": "true"}})

    def test_a_phase_that_left_its_resources_keeps_its_scratch_and_record(self):
        def phase(p):
            p.started("h1")
            return PhaseResult(cause=nsight_jobs.CAUSE_INFRA, reason="could not be removed",
                               left=True)
        self.fake.phase = phase
        summary = self.run_job()
        self.assertEqual(summary["cause"], nsight_jobs.CAUSE_INFRA)
        record = json.loads((self.base / "state" / "jobs" / "j0001.json").read_text())
        self.assertEqual((record["left"], record["handle"]), (True, "h1"))
        self.assertTrue((self.base / "state" / "scratch" / "j0001").is_dir())

    def test_a_phase_that_fails_because_the_broker_stops_is_stopped_with_it(self):
        """Seen live: a stop closed the transport under a running phase, whose call failed;
        the job is broker_stopping, not infra."""
        import threading
        running = threading.Event()

        def phase(p):
            p.started("h1")
            running.set()
            p.stopping.wait(10)
            raise OSError("the gateway's connection closed")
        self.fake.phase = phase
        job_id = self.broker.submit({"op": "submit", "trees": [{}], "build": "true",
                                     "run": {"shell": "true"}})
        self.assertTrue(running.wait(10))
        threading.Thread(target=self.broker.close).start()
        summary = self.broker.wait({"id": job_id, "timeout_s": 30})["summary"]
        self.assertEqual(summary["cause"], nsight_jobs.CAUSE_BROKER_STOPPING)
        self.assertIn("the gateway's connection closed", summary["reason"])

    def test_a_command_that_fails_has_the_code_cause(self):
        summary = self.run_job(run={"shell": "exit 3"})
        self.assertEqual((summary["outcome"], summary["cause"], summary["exit_code"]),
                         (nsight_jobs.CODE_FAILURE, nsight_jobs.CAUSE_CODE, 3))

    def test_a_log_past_the_output_limit_keeps_its_tail_and_the_job_its_results(self):
        self.fake.max_out = 20000
        summary = self.run_job(run={"shell": 'echo kept > "$NSIGHT_OUT/r.txt"; '
                                             'head -c 100000 /dev/zero; echo; echo the end'})
        self.assertEqual(summary["outcome"], nsight_jobs.OK, summary)
        run = summary["sides"][0]["runs"][0]
        self.assertEqual(run["tail"][-1], "the end")
        log = (self.clone / run["log"]).read_bytes()
        self.assertTrue(log.startswith(b"[nsight: the first "), log[:100])
        self.assertLessEqual(len(log), 1100)
        self.assertEqual((self.clone / "out" / "r.txt").read_text(), "kept\n")

    def test_an_out_starting_with_a_dash_is_refused_on_every_kind(self):
        with self.assertRaisesRegex(BadRequest, "must not start with '-'"):
            self.broker.submit({"op": "submit", "trees": [{}], "run": {"shell": "true"},
                                "out": "-x"})


KEYS = ["%024x" % i for i in range(1, 6)]


class Stores(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)

    def test_an_image_store_builds_what_no_image_holds_on_the_best_base(self):
        removed = []
        images = store.ImageStore(self.base / "images.json", 2, removed.append, max_keys=3)
        plan = images.plan(KEYS[:2])
        self.assertEqual((plan.build, plan.base, plan.image), (KEYS[:2], None, None))
        images.keep(plan, {k: None for k in KEYS[:2]}, "img-1")
        self.assertEqual(plan.image, "img-1")
        self.assertEqual(images.plan(KEYS[:2]).image, "img-1")
        plan = images.plan(KEYS[1:3])  # one held: built on img-1's set
        self.assertEqual(plan.build, [KEYS[2]])
        self.assertEqual(images.image_of(plan.base), "img-1")
        images.keep(plan, {KEYS[2]: None}, "img-2")
        self.assertEqual(images.plan(KEYS[:3]).image, "img-2")  # holds all three
        plan = images.plan([KEYS[3]])  # img-2 is full: the environment image
        self.assertEqual((plan.build, plan.base), ([KEYS[3]], None))
        images.keep(plan, {KEYS[3]: None}, "img-3")
        self.assertEqual(images.evict(plan, [KEYS[3]]), ["img-1"])  # cap 2, LRU first
        self.assertEqual(removed, ["img-1"])

    def keep(self, images, key, image):
        images.keep(images.plan([key]), {key: None}, image)

    def test_an_image_store_keeps_an_image_only_when_every_key_of_the_plan_built(self):
        images = store.ImageStore(self.base / "images.json", 8, lambda image: None)
        plan = images.plan(KEYS[:2])
        images.keep(plan, {KEYS[0]: None}, "img-1")
        self.assertIsNone(plan.image)
        self.assertEqual(images.index.load(), {})

    def test_an_image_store_forgets_every_image_holding_a_lost_key(self):
        images = store.ImageStore(self.base / "images.json", 8, lambda image: None)
        self.keep(images, KEYS[0], "img-1")
        self.keep(images, KEYS[1], "img-2")
        images.forget([KEYS[0]])
        self.assertIsNone(images.plan([KEYS[0]]).image)
        self.assertEqual(images.plan([KEYS[1]]).image, "img-2")

    def test_an_image_whose_delete_fails_is_kept(self):
        def remove(image):
            raise OSError("no")
        images = store.ImageStore(self.base / "images.json", 0, remove)
        self.keep(images, KEYS[0], "img-1")
        self.assertEqual(images.evict(store.Plan(), []), [])
        self.assertEqual(images.plan([KEYS[0]]).image, "img-1")

    def test_a_remote_store_keeps_sizes_and_removes_where_the_builds_are(self):
        asked = []
        remote = store.RemoteStore(self.base / "builds.json", 10,
                                   lambda keys: (asked.append(keys), keys[:1])[1])
        remote.keep(store.Plan(), {KEYS[0]: None, KEYS[1]: None}, {KEYS[0]: 8, KEYS[1]: 8})
        self.assertEqual(remote.plan(KEYS[:3]).build, [KEYS[2]])
        self.assertEqual(remote.view(store.Plan(), KEYS[:2]), {KEYS[0]: None, KEYS[1]: None})
        self.assertEqual(remote.evict(store.Plan(), [KEYS[1]]), [KEYS[0]])
        self.assertEqual(asked, [[KEYS[0]]])
        self.assertEqual(remote.plan(KEYS[:2]).build, [KEYS[0]])

    def test_a_remote_store_records_only_what_the_substrate_kept(self):
        remote = store.RemoteStore(self.base / "builds.json", 1 << 30, lambda keys: keys)
        remote.keep(store.Plan(), {KEYS[0]: None, KEYS[1]: None}, {KEYS[1]: 8})
        self.assertEqual(remote.plan(KEYS[:2]).build, [KEYS[0]])

    def test_clear_removes_every_kept_build_and_names_what_is_left(self):
        removed = []

        def remove(image):
            if image == "img-2":
                raise OSError("busy")
            removed.append(image)
        images = store.ImageStore(self.base / "images.json", 8, remove)
        self.keep(images, KEYS[0], "img-1")
        self.keep(images, KEYS[1], "img-2")
        self.assertEqual(images.clear(), ["img-2"])
        self.assertEqual(removed, ["img-1"])
        self.assertEqual(images.plan([KEYS[1]]).image, "img-2")  # kept: tried again next time

        remote = store.RemoteStore(self.base / "builds.json", 1 << 30, lambda keys: keys[1:])
        remote.keep(store.Plan(), {KEYS[0]: None, KEYS[1]: None}, {KEYS[0]: 8, KEYS[1]: 8})
        self.assertEqual(remote.clear(), [KEYS[0]])

        dirs = store.DirStore(self.base / "builds", 1 << 30)
        b = dirs.staging("j0001", 0, self.base)
        dirs.keep(store.Plan(), {KEYS[2]: b})
        self.assertEqual(dirs.clear(), [])
        self.assertFalse(dirs.has(KEYS[2]))

    def test_forget_main_names_what_is_left_and_exits_1(self):
        broker = fake_substrate.FakeBroker("s1", self.base, self.base / "state")
        broker.substrate.forget = lambda: ["the image img-9"]
        err = __import__("io").StringIO()
        with mock.patch("sys.stderr", err):
            self.assertEqual(forget_main(broker, "nsight-fake-broker"), 1)
        self.assertIn("nsight-fake-broker: not removed from the substrate: the image img-9",
                      err.getvalue())
        broker.substrate.forget = lambda: []
        self.assertEqual(forget_main(broker, "nsight-fake-broker"), 0)

class Pins(unittest.TestCase):
    def test_two_pins_waiting_on_one_preparation_both_answer_pinned(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        (base / "clone").mkdir()
        broker = fake_substrate.FakeBroker("s1", base / "clone", base / "state")
        self.addCleanup(broker.close)
        broker.substrate.pin_wait_s = 30
        release, waiting = threading.Event(), threading.Condition()
        waiters = []
        real_prepare = broker.substrate.prepare

        def prepare(*a):
            release.wait()
            return real_prepare(*a)
        broker.substrate.prepare = prepare

        class Event(threading.Event):
            def wait(self, timeout=None):
                with waiting:
                    waiters.append(self)
                    waiting.notify_all()
                return super().wait(timeout)
        answers = []

        def pin():
            try:
                answers.append(broker.pin({"gpu": "gb10"})["state"])
            except Exception as e:
                answers.append("%s: %s" % (type(e).__name__, e))
        threads_ns = types.SimpleNamespace(Event=Event, Lock=threading.Lock,
                                           Thread=threading.Thread)
        with mock.patch("nsightbrokers.broker.threading", threads_ns):
            threads = [threading.Thread(target=pin) for _ in range(2)]
            for t in threads:
                t.start()
            with waiting:
                self.assertTrue(waiting.wait_for(lambda: len(waiters) == 2, 30))
            release.set()
            for t in threads:
                t.join(30)
        self.assertEqual(answers, ["pinned", "pinned"])


if __name__ == "__main__":
    unittest.main()
