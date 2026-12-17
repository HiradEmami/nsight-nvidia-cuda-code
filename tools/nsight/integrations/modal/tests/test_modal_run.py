#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The run phase of a Modal job (nsight_modal/substrate.py), through the broker, over the stub
`modal` whose Sandboxes are scripted: what each returns is the result tar the job runtime would
leave. (test_nsight_run_modal.py runs the real runtime scripts.)
"""
import gzip
import io
import json
import shlex
import sys
import tarfile
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path[:0] = [str(HERE), str(HERE.parent / "host"), str(REPO / "libexec")]
import nsight_jobs  # noqa: E402
import modal_fakes  # noqa: E402
from modal_fakes import TOKEN_ID, TOKEN_SECRET  # noqa: E402
from test_modal_broker import Base, TOOLS  # noqa: E402

# What the runtime's compile prints for builds that all succeeded.
COMPILED = "nsight-build: started\ncompiled\nnsight-build: done\n"


def result_tar(members, mode=0o644):
    """A gzip tar of {name: bytes}, as a job leaves its results."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), mode
            tar.addfile(info, io.BytesIO(data))
    return gzip.compress(raw.getvalue())


def input_files(sandbox):
    """{name: bytes} of the input tar a job's Sandbox was given."""
    with tarfile.open(fileobj=io.BytesIO(sandbox.files["/nsight/in.tgz"]), mode="r:gz") as tar:
        return {m.name: tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()}


class JobBase(Base):
    """A pinned session whose Sandboxes run scripts the test gives them."""

    def setUp(self):
        super().setUp()
        self.broker.substrate.pin_wait_s = 5
        self.pin_done("l4")
        self.run_exit = 0
        self.run_files = {"x.txt": b"hello\n"}
        self.seen = []
        self.modal.exec_handler = self.handler

    def handler(self, sandbox, argv, workdir):
        """What a Sandbox's command does, by the script it is given."""
        if "runtime/compile" in " ".join(argv):
            return 0, COMPILED
        script = argv[2] if len(argv) > 2 and argv[0] == "bash" else ""
        if "runtime/run" in script:
            return self.run_phase(sandbox, argv)
        return 0, ""

    def run_phase(self, sandbox, argv):
        files = input_files(sandbox)
        job = files["spec/job"].decode()
        sides = [l.split() for l in files["spec/sides"].decode().splitlines() if l.strip()]
        rounds = int(files.get("spec/rounds", b"1").decode())
        out = self.out
        members = {}
        for side, key in sides:
            for r in range(1, rounds + 1):
                rec = "%s/.nsight-job/%s/runs/%s/r%d" % (out, job, side, r)
                members[rec + "/rc"] = ("%d\n" % self.run_exit).encode()
                members[rec + "/seconds"] = b"1.5\n"
                members[rec + "/log"] = b"ran the command\n"
        for name, data in self.run_files.items():
            members["%s/%s" % (out, name)] = data
        self.seen.append({"record": self.broker.load(job), "files": files})
        sandbox.files["/nsight/result.tgz"] = result_tar(members)
        return 0, "job output\n"

    out = "out"

    def submit_and_wait(self, **kw):
        answer = self.broker.handle(self.job(**kw))
        self.assertTrue(answer["ok"], answer)
        done = self.broker.handle({"op": "wait", "id": answer["id"], "timeout_s": 60})
        self.assertEqual(done["state"], "finished", done)
        return done["summary"]

    def job(self, **kw):
        request = {"op": "submit", "trees": [{}], "build": "make", "run": {"argv": ["./k"]},
                   "out": self.out}
        request.update(kw)
        return request

    def sandboxes_of(self, kind):
        return [s for s in self.modal.sandboxes.values() if s.tags.get("nsight-kind") == kind]


class Targets(JobBase):
    """The GPU's targets come from the offer's table at the pin: no job finds them out on a GPU
    Sandbox that may take minutes to start."""

    def source_spec(self, build_sandbox):
        with tarfile.open(fileobj=io.BytesIO(build_sandbox.files["/nsight/source.tgz"]),
                          mode="r:gz") as tar:
            return {m.name: tar.extractfile(m).read() for m in tar.getmembers()
                    if m.name in ("spec/cuda_arch", "spec/cpu_arch")}

    def test_the_pin_holds_the_targets_and_no_job_probes_a_gpu(self):
        pin = json.loads((self.state / "pin.json").read_text())
        self.assertEqual((pin["cuda_arch"], pin["cpu_arch"]), ("89", "x86-64-v3"))
        self.submit_and_wait()
        self.assertEqual(self.sandboxes_of("probe"), [])
        # a first job starts exactly one CPU Sandbox (the build) and one GPU Sandbox (the run)
        self.assertEqual(sorted(s.tags["nsight-kind"] for s in self.modal.sandboxes.values()
                                if s.tags.get("nsight-job") == "j0001"), ["build", "job"])

    def test_the_builds_are_made_for_the_pinned_gpus_targets(self):
        self.submit_and_wait()
        self.assertEqual(self.source_spec(self.sandboxes_of("build")[0]),
                         {"spec/cuda_arch": b"89", "spec/cpu_arch": b"x86-64-v3"})

    def test_the_run_gets_the_same_targets_in_its_spec(self):
        self.submit_and_wait()
        files = input_files(self.sandboxes_of("job")[0])
        self.assertEqual((files["spec/cuda_arch"], files["spec/cpu_arch"]), (b"89", b"x86-64-v3"))


class Run(JobBase):
    def test_a_job_returns_its_files_and_the_record_of_its_run(self):
        summary = self.submit_and_wait()
        self.assertEqual(summary["exit_code"], 0)
        self.assertEqual((self.clone / "out" / "x.txt").read_text(), "hello\n")
        self.assertIn("out/x.txt", summary["files"])
        self.assertEqual(summary["sides"][0]["runs"][0]["exit_code"], 0)
        self.assertEqual(summary["job"]["kind"], "modal")
        self.assertEqual(summary["job"]["gpu"], "l4")

    def test_the_job_runs_on_its_trees_image_and_the_pinned_gpu_with_tags_and_sizes(self):
        self.submit_and_wait()
        (job,) = self.sandboxes_of("job")
        (build,) = self.sandboxes_of("build")
        built = [i for i in self.modal.images.values() if i.object_id != "im-1"]
        self.assertEqual(job.kwargs["gpu"], "L4")
        self.assertEqual((job.kwargs["cpu"], job.kwargs["memory"]), (4, 16384))
        self.assertEqual(job.kwargs["tags"], {"nsight-kind": "job", "nsight-session": "s1",
                                              "nsight-job": "j0001"})
        self.assertIn(job.kwargs["image"].object_id, {i.object_id for i in built})
        self.assertFalse(job.kwargs.get("volumes"))  # the tools are in the image, not mounted

    def test_the_job_input_holds_the_spec_with_the_argv_and_the_runtime(self):
        self.submit_and_wait(rounds=2)
        files = input_files(self.sandboxes_of("job")[0])
        self.assertEqual(files["spec/argv"], b"./k\x00")
        self.assertEqual(files["spec/rounds"], b"2")
        self.assertEqual(files["spec/cuda_arch"], b"89")
        self.assertIn("runtime/run", files)
        self.assertEqual(files["spec/job"], b"j0001")

    def test_the_run_command_never_holds_the_jobs_argv(self):
        self.submit_and_wait(run={"argv": ["echo", "SECRET-ARG"]})
        job = self.sandboxes_of("job")[0]
        self.assertFalse([a for a in job.execs if "SECRET-ARG" in " ".join(a)])

    def test_the_tools_were_put_in_the_image_at_the_pin_and_no_job_uploads_them(self):
        self.submit_and_wait()
        self.submit_and_wait()
        copies = [kw["remote"] for n, kw in self.modal.calls if n == "Sandbox.copy_from_local"]
        self.assertEqual(copies.count("/nsight/tools.tgz"), 1)  # once, by the pin's Sandbox

    def test_the_default_time_limit_is_an_hour_and_a_shorter_one_is_passed_on(self):
        self.submit_and_wait()
        self.submit_and_wait(time_min=5)
        first, second = self.sandboxes_of("job")
        # the Sandbox lives past the command's limit by the setup allowance and Modal's slack, so
        # the broker's own deadline ends an overrun and says so
        self.assertEqual(first.kwargs["timeout"], 60 * 60 + 120 + 300)
        self.assertEqual(second.kwargs["timeout"], 5 * 60 + 120 + 300)

    def test_a_longer_limit_than_the_offers_is_the_offers(self):
        self.submit_and_wait(time_min=100000)
        self.assertEqual(self.sandboxes_of("job")[0].kwargs["timeout"], 86400)

    def test_a_build_alone_runs_no_gpu_sandbox(self):
        summary = self.submit_and_wait(run=None)
        self.assertEqual(self.sandboxes_of("job"), [])
        self.assertEqual(summary["exit_code"], 0)

    def test_the_exit_code_is_the_commands(self):
        self.run_exit = 3
        summary = self.submit_and_wait()
        self.assertEqual(summary["exit_code"], 3)

    def test_the_record_names_the_sandbox_while_the_job_runs(self):
        before = time.time()
        self.submit_and_wait()
        record = self.seen[0]["record"]
        self.assertEqual(record["state"], "running")
        sandbox, phase, gpu, started = record["handle"].split("/")
        self.assertEqual((sandbox, phase, gpu), (self.sandboxes_of("job")[0].object_id, "run",
                                                 "l4"))
        self.assertLessEqual(int(before), int(started))
        final = self.broker.load("j0001")
        self.assertEqual(final["state"], "finished")

    def test_a_finished_job_is_audited_and_its_sandbox_stopped(self):
        self.submit_and_wait()
        events = [e["event"] for e in self.audit()]
        self.assertEqual(events[-2:], ["submit", "finish"])
        self.assertTrue(all(s.terminated.is_set() for s in self.modal.sandboxes.values()))


class Cost(JobBase):
    def test_the_price_of_a_sandbox_second_adds_gpu_cpu_and_memory_at_the_sandbox_rate(self):
        # an L4's list price x3, 4 cores and 16 GiB, for 100 s
        self.assertAlmostEqual(self.sub.sandbox_cost(100, 4, 16384, 0.000222),
                               100 * (0.000222 * 3 + 4 * 0.00003942 + 16 * 0.00000667))
        self.assertAlmostEqual(self.sub.sandbox_cost(10, 8, 16384, 0),
                               10 * (8 * 0.00003942 + 16 * 0.00000667))

    def test_the_summary_reports_a_cost_estimate_for_the_build_and_the_run(self):
        summary = self.submit_and_wait()
        cost = summary["job"]["cost_usd_estimate"]
        self.assertEqual(sorted(cost), ["build", "run"])
        self.assertTrue(all(isinstance(v, float) and v >= 0 for v in cost.values()))
        # the wait for a Sandbox is its own figure: a slow job is the GPU's or the command's
        self.assertEqual(sorted(summary["job"]["timing"]),
                         ["compile_s", "copy_in_s", "copy_out_s", "run_s", "sandbox_create_s"])

    def test_a_cost_is_the_sum_of_what_each_sandbox_billed(self):
        from unittest import mock
        from nsight_modal import sdk
        real = sdk.ModalSdk.run

        def run(self_, *a, **kw):
            ran = real(self_, *a, **kw)
            ran.billed_s = 100.0
            return ran
        with mock.patch.object(sdk.ModalSdk, "run", run):
            summary = self.submit_and_wait()
        gpu = self.sub.sandbox_cost(100.0, 4, 16384, 0.000222)
        self.assertEqual(summary["job"]["cost_usd_estimate"]["run"], round(gpu, 4))


class Failures(JobBase):
    def test_a_failed_build_fails_the_job_at_its_build_and_runs_nothing(self):
        def handler(sandbox, argv, workdir):
            if "runtime/compile" in " ".join(argv):
                with tarfile.open(fileobj=io.BytesIO(sandbox.files["/nsight/source.tgz"]),
                                  mode="r:gz") as tar:
                    key = sorted({n.split("/")[1] for n in tar.getnames()
                                  if n.startswith("trees/") and n.count("/") >= 1})[0]
                return 1, ("nsight-build: started\nnsight-build: failed %s\nnvcc fatal: boom\n"
                           "nsight-build: done failed %s\n" % (key, key))
            return 0, ""
        self.modal.exec_handler = handler
        summary = self.submit_and_wait()
        self.assertNotEqual(summary["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertNotEqual(summary["exit_code"], 0)
        self.assertEqual(self.sandboxes_of("job"), [])  # no GPU was started
        self.assertIn("nvcc fatal: boom", json.dumps(summary))

    def test_modal_refusing_the_gpu_sandbox_finishes_the_job_as_an_infrastructure_failure(self):
        real = self.modal.hit

        def hit(what, **kw):
            if what == "Sandbox.create" and kw.get("gpu"):
                raise modal_fakes.ResourceExhaustedError("no L4 free, token %s" % TOKEN_SECRET)
            return real(what, **kw)
        self.modal.hit = hit
        summary = self.submit_and_wait()
        self.assertEqual(summary["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("no L4 free", summary["reason"])
        self.assertNotIn(TOKEN_SECRET, json.dumps(summary))
        self.assertNotIn(TOKEN_SECRET, self.state_text())

    def test_a_job_past_its_wall_clock_is_terminated_at_its_time_limit(self):
        from unittest import mock
        self.modal.hang_exec = "runtime/run"
        # a job's limit is minutes; the wall clock is in seconds: shorten it for the test
        with mock.patch.object(self.sub, "wall_s", lambda phase, request: 1):
            summary = self.submit_and_wait(time_min=5)
        self.assertEqual((summary["outcome"], summary["cause"]),
                         (nsight_jobs.INFRA_FAILURE, nsight_jobs.CAUSE_TIME_LIMIT))
        self.assertEqual(summary["reason"], "the job's run phase reached its time limit of 5 min")
        self.assertTrue(all(s.terminated.is_set() for s in self.modal.sandboxes.values()))

    def test_a_job_that_removes_the_commands_state_ends_at_once_not_at_its_time_limit(self):
        def handler(sandbox, argv, workdir):
            if "runtime/compile" in " ".join(argv):
                return 0, COMPILED
            if argv[0] == "bash" and len(argv) > 2 and "runtime/run" in argv[2]:
                sandbox.detached.clear()  # the job ran `rm -rf /nsight/drive`
                sandbox.terminated.wait(60)
            return 0, ""
        self.modal.exec_handler = handler
        summary = self.submit_and_wait()
        self.assertEqual((summary["outcome"], summary["cause"]),
                         (nsight_jobs.INFRA_FAILURE, nsight_jobs.CAUSE_INFRA))
        self.assertIn("lost its state", summary["reason"])

    def test_a_sandbox_that_exits_nonzero_is_an_infrastructure_failure_with_its_log(self):
        def handler(sandbox, argv, workdir):
            if "runtime/compile" in " ".join(argv):
                return 0, COMPILED
            if argv[0] == "bash" and len(argv) > 2 and "runtime/run" in argv[2]:
                return 94, "tar: disk full\n"
            return 0, ""
        self.modal.exec_handler = handler
        summary = self.submit_and_wait()
        self.assertEqual(summary["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("exit 94", summary["reason"])
        self.assertIn("disk full", summary["reason"])

    def test_a_job_that_leaves_no_result_is_an_infrastructure_failure(self):
        def handler(sandbox, argv, workdir):
            if "runtime/compile" in " ".join(argv):
                return 0, COMPILED
            return 0, "nothing written\n"
        self.modal.exec_handler = handler
        summary = self.submit_and_wait()
        self.assertEqual(summary["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("without a result", summary["reason"])

    def test_a_result_tar_with_hostile_member_names_is_refused(self):
        for name in ("../escape", "/abs/path", "other/x"):
            with self.subTest(name=name):
                def handler(sandbox, argv, workdir, name=name):
                    if "runtime/compile" in " ".join(argv):
                        return 0, COMPILED
                    if argv[0] == "bash" and len(argv) > 2 and "runtime/run" in argv[2]:
                        sandbox.files["/nsight/result.tgz"] = result_tar({name: b"x"})
                    return 0, ""
                self.modal.exec_handler = handler
                summary = self.submit_and_wait()
                self.assertEqual(summary["outcome"], nsight_jobs.INFRA_FAILURE)
                self.assertIn("unusable result tar", summary["reason"])
                self.assertFalse((self.root / "escape").exists())

    def test_a_result_over_the_limit_is_not_copied_and_the_reason_names_the_limit(self):
        self.broker.substrate.max_out = 100
        self.run_files = {"big.bin": b"x" * 5000}
        summary = self.submit_and_wait()
        self.assertEqual((summary["outcome"], summary["cause"]),
                         (nsight_jobs.INFRA_FAILURE, nsight_jobs.CAUSE_STOPPED_AT_LIMIT))
        self.assertIn("more than the 100", summary["reason"])
        self.assertFalse((self.clone / "out" / "big.bin").exists())
        self.assertEqual(self.modal.names("Sandbox.copy_to_local"), [])  # measured, not copied

    def test_a_result_that_unpacks_past_ten_times_the_limit_is_not_unpacked(self):
        self.broker.substrate.max_out = 1000
        self.run_files = {"zeros.bin": b"\0" * 20000}
        summary = self.submit_and_wait()
        self.assertEqual((summary["outcome"], summary["cause"]),
                         (nsight_jobs.INFRA_FAILURE, nsight_jobs.CAUSE_STOPPED_AT_LIMIT), summary)
        self.assertIn("unpacks to more than 10000 bytes", summary["reason"])
        self.assertFalse((self.clone / "out" / "zeros.bin").exists())

    def test_a_tree_over_the_input_limit_is_rejected_and_nothing_reaches_modal(self):
        self.broker.substrate.max_in = 3  # the tree holds 7 bytes
        summary = self.submit_and_wait()
        self.assertEqual(summary["outcome"], nsight_jobs.REJECTED)
        self.assertEqual(self.sandboxes_of("build"), [])

    def test_a_pinned_image_modal_expired_says_to_pin_again_and_the_next_pin_builds_it(self):
        pin = json.loads((self.state / "pin.json").read_text())
        self.modal.expired.add(pin["image"])
        summary = self.submit_and_wait()
        self.assertEqual(summary["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("gone from Modal", summary["reason"])
        self.assertIn("nsight-run pin --kind modal l4", summary["reason"])
        started = [s for s in self.modal.sandboxes.values() if s.tags.get("nsight-job") == "j0001"]
        self.assertEqual(started, [])  # no Sandbox was started on a dead image
        self.assertIn("expired", json.loads((self.state / "pin.json").read_text())["gone"])
        # a job is refused until the pin is made again, and the next pin builds the image anew
        with self.assertRaises(self.BadRequest) as e:
            self.broker.handle(self.job())
        self.assertIn("expired", str(e.exception))
        self.assertIn("nsight-run pin --kind modal l4", str(e.exception))
        again = self.pin_done()
        self.assertNotIn("gone", json.loads((self.state / "pin.json").read_text()))
        self.assertEqual(len(self.modal.names("Image.build")), 2)
        self.assertNotEqual(again["image"], pin["image"])
        self.assertEqual(self.submit_and_wait()["exit_code"], 0)

    def test_a_kept_image_modal_expired_is_forgotten_and_the_trees_are_built_again(self):
        self.submit_and_wait()
        (kept,) = [v["image"] for v in self.broker.substrate.builds.index.load().values()]
        self.modal.expired.add(kept)
        summary = self.submit_and_wait()
        self.assertEqual(summary["exit_code"], 0, summary)
        self.assertEqual(len(self.sandboxes_of("build")), 2)  # built again, not run on a dead image
        self.assertNotIn(kept, [v["image"] for v in
                                self.broker.substrate.builds.index.load().values()])
        self.assertIn("gone from Modal", self.note_text())

    def test_a_job_waiting_for_modal_to_start_a_sandbox_says_so_to_the_agent_waiting_on_it(self):
        self.modal.create_gate = threading.Event()
        self.addCleanup(self.modal.create_gate.set)
        answer = self.broker.handle(self.job())
        detail, deadline = None, time.monotonic() + 15
        while time.monotonic() < deadline and not detail:
            detail = self.broker.handle({"op": "wait", "id": answer["id"],
                                         "timeout_s": 0.2}).get("detail")
        self.assertIn("waiting for Modal to start", detail or "")
        self.modal.create_gate.set()
        done = self.broker.handle({"op": "wait", "id": answer["id"], "timeout_s": 30})
        self.assertEqual(done["state"], "finished")
        self.assertNotIn("detail", done)  # said only while it is true

    def test_a_sandbox_that_would_not_stop_is_named_in_the_summary_and_the_log(self):
        from unittest import mock
        from nsight_modal import sdk
        self.modal.fail["Sandbox.terminate"] = modal_fakes.Error("network down")
        with mock.patch.object(sdk, "TERMINATE_BACKOFF_S", 0):
            summary = self.submit_and_wait()
        stuck = summary["job"]["unstopped_sandboxes"]
        self.assertEqual(stuck, {"build": self.sandboxes_of("build")[0].object_id,
                                 "run": self.sandboxes_of("job")[0].object_id})
        self.assertIn("could not be stopped", self.note_text())
        self.assertEqual([e["sandbox"] for e in self.audit() if e["event"] == "unstopped"],
                         [stuck["build"], stuck["run"]])
        self.assertEqual(summary["exit_code"], 0)  # the job itself ran

    def test_a_record_that_cannot_be_saved_still_ends_the_job_and_frees_the_session(self):
        real = self.broker.save

        def save(job_id, record):
            if record.get("state") == "finished":
                raise OSError("disk full")
            return real(job_id, record)
        self.broker.save = save
        first = self.broker.handle(self.job())
        done = self.broker.handle({"op": "wait", "id": first["id"], "timeout_s": 30})
        self.assertEqual(done["state"], "finished")  # from memory: the record is not on disk
        self.assertIn("recording j0001 failed: OSError: disk full", self.note_text())
        self.broker.save = real
        second = self.broker.handle(self.job())  # not "job j0001 is still in progress"
        self.assertTrue(second["ok"], second)
        self.broker.handle({"op": "wait", "id": second["id"], "timeout_s": 30})

    def test_a_broker_that_is_stopping_cancels_a_job_in_flight(self):
        self.modal.hang_exec = "runtime/run"
        answer = self.broker.handle(self.job())
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not self.sandboxes_of("job"):
            time.sleep(0.05)
        self.assertTrue(self.sandboxes_of("job"))
        self.broker.closing.set()
        done = self.broker.handle({"op": "wait", "id": answer["id"], "timeout_s": 30})
        self.assertEqual((done["summary"]["outcome"], done["summary"]["cause"]),
                         (nsight_jobs.INFRA_FAILURE, nsight_jobs.CAUSE_BROKER_STOPPING))
        self.assertIn("stopping", done["summary"]["reason"])


if __name__ == "__main__":
    unittest.main()
