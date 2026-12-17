#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Modal transport (nsight_modal/sdk.py): what the substrate asks of Modal, over the stub
`modal` (modal_fakes.py); and the detached-command scripts it runs in a Sandbox, run by real
bash on this host.
"""
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path[:0] = [str(HERE), str(HERE.parent / "host"), str(REPO / "libexec")]
import modal_fakes  # noqa: E402
from modal_fakes import TOKEN_ID, TOKEN_SECRET  # noqa: E402


class SdkCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.modal = modal_fakes.install_fake_modal(self)
        from nsight_modal import sdk
        self.sdk_module = sdk
        self.sdk = sdk.ModalSdk(TOKEN_ID, TOKEN_SECRET)

    def patch(self, **values):
        for name, value in values.items():
            patcher = mock.patch.object(self.sdk_module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def probe(self):
        """The id of a Sandbox, for a test to make a call to Modal with."""
        import modal  # the stub on sys.modules
        return modal.Sandbox.create(tags={}).object_id

    def terminated(self):
        return [s for s in self.modal.sandboxes.values() if s.terminated.is_set()]

    def source(self):
        src = self.tmp / "source.tgz"
        src.write_bytes(b"TAR")
        return src

    def compile(self, **kw):
        args = dict(image_id="im-base", source_tar=self.source(),
                    command="bash runtime/compile", cpus=8, mem_mb=16384,
                    tags={"nsight-session": "s", "nsight-job": "j0001", "nsight-kind": "build"},
                    cache_volume="nsight-builds-s", wall_s=600)
        args.update(kw)
        return self.sdk.compile(**args)

    def run_job(self, **kw):
        (self.tmp / "in.tgz").write_bytes(b"INPUT")
        args = dict(image_id="im-built", gpu="l4", command="RUNCMD",
                    inputs=[(self.tmp / "in.tgz", "/nsight/in.tgz")],
                    result_path="/nsight/result.tgz", result_dest=self.tmp / "result.tgz",
                    max_result_bytes=1 << 20, cpus=4, mem_mb=16384,
                    tags={"nsight-session": "s", "nsight-job": "j0001", "nsight-kind": "job"},
                    wall_s=60, started=lambda sid: None, stop=lambda: False)
        args.update(kw)
        return self.sdk.run(**args)

    def runs(self, rc=0, result=b"RESULT", hold=None):
        """The job command exits `rc`, leaving `result` (None: nothing), once `hold` is set."""
        def handler(sb, argv, workdir):
            if "RUNCMD" in " ".join(argv):
                if hold is not None:
                    hold.wait(30)
                if result is not None:
                    sb.files["/nsight/result.tgz"] = result
                return rc, "job output\n"
            return 0, ""
        self.modal.exec_handler = handler

    def ops(self):
        return [c["argv"][3] for c in self.modal.names("Sandbox.exec")
                if len(c["argv"]) > 3 and c["argv"][:2] == ("bash", "-c")]


class Tables(SdkCase):
    def test_the_gpus_their_prices_and_their_cuda_architectures(self):
        sdk = self.sdk_module
        self.assertEqual(set(sdk.GPUS), {"t4", "l4", "a10", "l40s", "a100-40gb", "a100-80gb",
                                         "h100", "h200", "b200"})
        self.assertEqual((sdk.GPUS["l4"], sdk.GPUS["b200"]), (0.000222, 0.001736))
        self.assertEqual(sdk.CUDA_ARCH, {"t4": "75", "l4": "89", "a10": "86", "l40s": "89",
                                         "a100-40gb": "80", "a100-80gb": "80", "h100": "90",
                                         "h200": "90", "b200": "100"})
        # the CPU the builds target: every Modal GPU host has AVX2, which x86-64-v3 asks for
        self.assertEqual((sdk.CPU_ARCH, sdk.MAX_TIME_MIN), ("x86-64-v3", 1440))

    def test_the_wait_for_a_sandbox_defaults_to_an_hour_so_a_job_waits_instead_of_failing(self):
        if "NSIGHT_MODAL_CREATE_WAIT_S" not in os.environ:
            self.assertEqual(self.sdk_module.CREATE_WAIT_S, 3600)


class Connect(SdkCase):
    def test_the_client_is_made_from_the_pair_and_the_app_is_created_if_missing(self):
        self.assertTrue(self.sdk.cancel(self.probe()))
        self.assertTrue(self.modal.names("Client.from_credentials"))
        app = self.modal.names("App.lookup")[0]
        self.assertEqual((app["name"], app["create"]), ("nsight-modal", True))

    def test_verify_asks_modal_and_returns_a_workspace_label(self):
        self.assertIsInstance(self.sdk_module.verify(TOKEN_ID, TOKEN_SECRET), str)
        self.assertTrue(self.modal.names("hello"))

    def test_verify_with_a_refused_pair_raises_401_without_the_secret(self):
        self.modal.fail["hello"] = modal_fakes.AuthError("bad token %s" % TOKEN_SECRET)
        with self.assertRaises(self.sdk_module.ModalError) as e:
            self.sdk_module.verify(TOKEN_ID, TOKEN_SECRET)
        self.assertEqual(e.exception.status, 401)
        self.assertNotIn(TOKEN_SECRET, str(e.exception))


class Compile(SdkCase):
    def test_compile_unpacks_runs_snapshots_and_terminates(self):
        self.modal.exec_handler = lambda sb, argv, workdir: (
            (0, "nsight-build: started\nbuilt it\n") if "runtime/compile" in " ".join(argv)
            else (0, ""))
        ran = self.compile()
        create = self.modal.names("Sandbox.create")[0]
        self.assertEqual((create["cpu"], create["memory"], create.get("gpu")), (8, 16384, None))
        self.assertEqual((create["tags"]["nsight-kind"], create["timeout"]), ("build", 900))
        self.assertIs(create["block_network"], True)
        sb = next(iter(self.modal.sandboxes.values()))
        self.assertEqual(sb.files["/nsight/source.tgz"], b"TAR")
        self.assertIn(("tar", "-xzf", "/nsight/source.tgz", "-C", "/nsight/src"), sb.execs)
        self.assertEqual((ran.rc, ran.cut, ran.log), (0, None, "nsight-build: started\nbuilt it\n"))
        snap = self.modal.names("Sandbox.snapshot_filesystem")[0]
        self.assertEqual(snap["ttl"], 7 * 24 * 3600)
        self.assertGreaterEqual(snap["timeout"], 300)  # a big build's snapshot takes a while
        self.assertTrue(ran.image.startswith("im-"))
        self.assertEqual((ran.sandbox, ran.stuck), (sb.object_id, False))
        self.assertIsInstance(ran.billed_s, float)
        self.assertEqual(len(self.terminated()), 1)

    def test_compile_runs_detached_in_the_source_directory_with_its_state_outside_tmp(self):
        self.compile()
        launch = [c for c in self.modal.names("Sandbox.exec")
                  if "runtime/compile" in " ".join(c["argv"])][0]
        self.assertEqual(launch["argv"][3:6], ("nsight-launch", "/nsight/drive", "/nsight/src"))

    def test_a_failed_compilation_keeps_no_image_and_says_how_it_ended(self):
        self.modal.exec_handler = lambda sb, argv, workdir: (
            (1, "nsight-build: started\nnvcc fatal: boom\n") if "runtime/compile" in " ".join(argv)
            else (0, ""))
        ran = self.compile()
        self.assertEqual((ran.rc, ran.image), (1, None))
        self.assertTrue(ran.log.endswith("nvcc fatal: boom\n"))
        self.assertEqual(self.modal.names("Sandbox.snapshot_filesystem"), [])
        self.assertEqual(len(self.terminated()), 1)

    def test_compile_mounts_the_cache_volume_at_nsight_cache(self):
        self.compile(cache_volume="nsight-builds-mine")
        create = self.modal.names("Sandbox.create")[0]
        self.assertEqual(create["volumes"]["/nsight-cache"].name, "nsight-builds-mine")
        self.assertTrue(self.modal.names("Volume.from_name")[0]["create"])

    def test_a_compile_that_outlasts_its_deadline_is_cut_short_and_terminated(self):
        self.modal.hang_exec = "runtime/compile"
        ran = self.compile(wall_s=1)
        self.assertEqual((ran.rc, ran.cut, ran.image), (None, "time_limit", None))
        self.assertEqual(len(self.terminated()), 1)

    def test_a_sandbox_modal_refuses_is_a_modal_error_without_the_token(self):
        self.modal.fail["Sandbox.create"] = modal_fakes.ResourceExhaustedError(
            "no capacity for %s" % TOKEN_SECRET)
        with self.assertRaises(self.sdk_module.ModalError) as e:
            self.compile()
        self.assertEqual((e.exception.status, e.exception.ran), (429, None))
        self.assertNotIn(TOKEN_SECRET, str(e.exception))
        self.assertIn("no capacity", str(e.exception))


class Started(SdkCase):
    """A broker that stops must stop a build Sandbox too: it bills 8 cores for up to two hours."""

    def test_started_is_told_the_sandbox(self):
        seen = []
        self.compile(started=seen.append)
        self.assertEqual(seen, [next(iter(self.modal.sandboxes.values())).object_id])

    def test_started_raising_terminates_the_sandbox_and_runs_nothing(self):
        class Refused(Exception):
            pass

        def refuse(sandbox_id):
            raise Refused("the broker is stopping")
        for call in (self.compile, self.run_job):
            with self.subTest(call=call.__name__), self.assertRaises(Refused) as e:
                call(started=refuse)
            self.assertEqual(e.exception.ran.sandbox, self.terminated()[-1].object_id)
        self.assertEqual(len(self.terminated()), 2)
        self.assertEqual([c for c in self.modal.names("Sandbox.exec")
                          if "runtime/compile" in " ".join(c["argv"])
                          or "RUNCMD" in " ".join(c["argv"])], [])

    def test_a_compile_the_broker_stops_is_cut_short_and_terminated(self):
        self.modal.hang_exec = "runtime/compile"
        flag = threading.Event()
        threading.Timer(0.3, flag.set).start()
        ran = self.compile(stop=flag.is_set, wall_s=60)
        self.assertEqual(ran.cut, "stopped")
        self.assertEqual(len(self.terminated()), 1)


class SandboxStart(SdkCase):
    """Modal can take minutes to start a GPU Sandbox (the first live runs: 12 s, 89 s, over 100 s).
    The wait is bounded, the broker stopping ends it, and a Sandbox Modal starts after the caller
    gave up is stopped at once: nobody would be tracking it."""

    def setUp(self):
        super().setUp()
        self.patch(CREATE_WAIT_S=1)
        self.modal.create_gate = threading.Event()
        self.addCleanup(self.modal.create_gate.set)

    def late_sandbox_is_stopped(self):
        self.modal.create_gate.set()  # Modal starts the Sandbox after all
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not self.terminated():
            time.sleep(0.05)
        self.assertEqual(len(self.terminated()), 1)

    def test_a_sandbox_that_is_not_started_in_time_never_started(self):
        with self.assertRaises(self.sdk_module.NeverStarted) as e:
            self.run_job()
        self.assertIn("did not start a Sandbox within 1 s", str(e.exception))
        self.late_sandbox_is_stopped()

    def test_a_broker_that_stops_while_waiting_for_a_sandbox_gives_up_and_stops_it_if_it_comes(self):
        flag = threading.Event()
        threading.Timer(0.3, flag.set).start()
        self.patch(CREATE_WAIT_S=60)
        with self.assertRaises(self.sdk_module.Stopped) as e:
            self.run_job(stop=flag.is_set)
        self.assertIn("stopping", str(e.exception))
        self.late_sandbox_is_stopped()

    def test_a_sandbox_that_starts_in_time_is_used_as_before(self):
        self.modal.create_gate.set()
        self.runs()
        self.assertEqual(self.run_job().rc, 0)


class Terminate(SdkCase):
    """A Sandbox that cannot be stopped keeps billing: it is tried again, then said to be stuck."""

    def setUp(self):
        super().setUp()
        self.patch(TERMINATE_BACKOFF_S=0)
        self.runs()

    def test_a_terminate_that_keeps_failing_is_tried_three_times_then_stuck(self):
        self.modal.fail["Sandbox.terminate"] = modal_fakes.Error("network down")
        ran = self.run_job()
        self.assertEqual((ran.rc, ran.stuck), (0, True))  # the job still reports
        self.assertEqual(len(self.modal.names("Sandbox.terminate")), 3)

    def test_a_terminate_that_works_the_second_time_is_not_stuck(self):
        real, calls = self.modal.hit, []

        def hit(what, **kw):
            if what == "Sandbox.terminate":
                calls.append(1)
                if len(calls) == 1:
                    raise modal_fakes.Error("blip")
            return real(what, **kw)
        self.modal.hit = hit
        self.assertFalse(self.run_job().stuck)
        self.assertEqual(len(calls), 2)

    def test_a_sandbox_modal_says_is_gone_counts_as_stopped(self):
        self.modal.fail["Sandbox.terminate"] = modal_fakes.NotFoundError("no such Sandbox")
        self.assertFalse(self.run_job().stuck)
        self.assertEqual(len(self.modal.names("Sandbox.terminate")), 1)


class Run(SdkCase):
    def test_run_copies_inputs_and_returns_the_result_file(self):
        self.runs()
        seen = []
        ran = self.run_job(started=seen.append)
        create = self.modal.names("Sandbox.create")[0]
        self.assertEqual((create["gpu"], create["cpu"], create["memory"]), ("L4", 4, 16384))
        self.assertEqual(create["image"].object_id, "im-built")
        self.assertFalse(create.get("volumes"))  # the tools are in the image, not mounted
        self.assertIs(create["block_network"], True)  # the agent's command reaches nothing
        sb = next(iter(self.modal.sandboxes.values()))
        self.assertEqual(sb.files["/nsight/in.tgz"], b"INPUT")
        self.assertEqual((ran.rc, ran.cut, ran.has_result, ran.result_bytes), (0, None, True, 6))
        self.assertEqual((self.tmp / "result.tgz").read_bytes(), b"RESULT")
        self.assertEqual((ran.sandbox, seen), (sb.object_id, [sb.object_id]))
        self.assertIn("job output", ran.log)
        # what the Sandbox lived, which is what Modal bills: from created to terminated
        self.assertGreaterEqual(ran.billed_s, ran.phases["run_s"])
        # where the time went: waiting for the Sandbox (a GPU, the image), copying in and out
        self.assertEqual(sorted(ran.phases), ["copy_in_s", "copy_out_s", "create_s", "run_s"])
        self.assertEqual(len(self.terminated()), 1)

    def test_the_sandbox_outlives_the_wait_so_an_overrun_is_a_timeout_not_a_kill_by_modal(self):
        self.runs()
        self.run_job(wall_s=100)
        self.assertEqual(self.modal.names("Sandbox.create")[0]["timeout"], 100 + 300)

    def test_the_input_directory_is_made_before_an_input_is_copied_into_it(self):
        self.runs()
        self.run_job()
        calls = [n for n, kw in self.modal.calls if n in ("Sandbox.exec", "Sandbox.copy_from_local")]
        self.assertEqual(calls[:2], ["Sandbox.exec", "Sandbox.copy_from_local"])
        self.assertEqual(self.modal.names("Sandbox.exec")[0]["argv"], ("mkdir", "-p", "/nsight"))

    def test_a_result_larger_than_the_caller_takes_is_measured_and_not_copied(self):
        self.runs(result=b"x" * 5000)
        ran = self.run_job(max_result_bytes=100)
        self.assertEqual((ran.rc, ran.result_bytes, ran.has_result), (0, 5000, False))
        self.assertEqual(self.modal.names("Sandbox.copy_to_local"), [])
        self.assertFalse((self.tmp / "result.tgz").exists())

    def test_a_result_copy_that_breaks_is_a_scrubbed_modal_error_and_terminates(self):
        def handler(sb, argv, workdir):
            if "RUNCMD" in " ".join(argv):
                sb.files["/nsight/result.tgz"] = b"R"

                def broken(remote, local):
                    raise modal_fakes.Error("stream reset, token %s" % TOKEN_SECRET)
                sb.filesystem.copy_to_local = broken
            return 0, ""
        self.modal.exec_handler = handler
        with self.assertRaises(self.sdk_module.ModalError) as e:
            self.run_job()
        self.assertIn("stream reset", str(e.exception))
        self.assertNotIn(TOKEN_SECRET, str(e.exception))
        self.assertEqual(e.exception.ran.sandbox, self.terminated()[0].object_id)

    def test_a_nonzero_exit_without_a_result_says_so(self):
        self.runs(rc=7, result=None)
        ran = self.run_job()
        self.assertEqual((ran.rc, ran.has_result, ran.result_bytes), (7, False, None))

    def test_run_past_its_wall_clock_is_cut_short(self):
        self.modal.hang_exec = "RUNCMD"
        ran = self.run_job(wall_s=1)
        self.assertEqual((ran.rc, ran.cut), (None, "time_limit"))
        self.assertEqual(len(self.terminated()), 1)

    def test_run_stop_terminates_the_sandbox(self):
        self.modal.hang_exec = "RUNCMD"
        flag = threading.Event()
        threading.Timer(0.3, flag.set).start()
        ran = self.run_job(stop=flag.is_set, wall_s=60)
        self.assertEqual(ran.cut, "stopped")
        self.assertEqual(len(self.terminated()), 1)

    def test_a_sandbox_modal_refuses_is_a_modal_error(self):
        self.modal.fail["Sandbox.create"] = modal_fakes.ResourceExhaustedError("no L4 free")
        with self.assertRaises(self.sdk_module.ModalError) as e:
            self.run_job()
        self.assertEqual(e.exception.status, 429)


class Detached(SdkCase):
    """The command runs detached in the Sandbox (it outlives the connection that started it),
    and the transport asks after it: a lost connection is waited out, the client is made again
    and the Sandbox found again by its id; only the job's own time limit ends the wait."""

    def setUp(self):
        super().setUp()
        self.patch(DETACH_POLL_S=0.02, DETACH_POLL_MAX_S=0.05, OUTAGE_PAUSE_S=0.02,
                   OUTAGE_PAUSE_MAX_S=0.05, TERMINATE_BACKOFF_S=0)
        self.exc = sys.modules["modal"].exception
        self.gate = threading.Event()
        self.addCleanup(self.gate.set)

    def in_background(self, **kw):
        out = []
        thread = threading.Thread(target=lambda: out.append(self.run_job(**kw)), daemon=True)
        thread.start()
        return thread, out

    def until(self, what, ok, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not ok():
            time.sleep(0.01)
        self.assertTrue(ok(), what)

    def ran_commands(self):
        return [c for c in self.modal.names("Sandbox.exec.launch")]

    def test_the_command_is_launched_detached_and_asked_after(self):
        self.runs()
        ran = self.run_job()
        self.assertEqual(ran.rc, 0)
        ops = self.ops()
        self.assertEqual(ops[:2], ["nsight-launch", "nsight-poll"])
        self.assertIn("nsight-size", ops)
        self.assertIn("job output", ran.log)

    def test_an_outage_while_the_command_runs_does_not_end_the_job(self):
        self.runs(hold=self.gate)
        thread, out = self.in_background()
        self.until("launched", lambda: self.modal.names("Sandbox.exec.launch"))
        self.modal.fail_n["Sandbox.exec.poll"] = [self.exc.ConnectionError("down")] * 3
        self.until("the outage was seen", lambda: not self.modal.fail_n["Sandbox.exec.poll"])
        self.gate.set()
        thread.join(30)
        (ran,) = out
        self.assertEqual((ran.rc, ran.has_result), (0, True))
        self.assertEqual((self.tmp / "result.tgz").read_bytes(), b"RESULT")
        self.assertGreaterEqual(len(self.modal.names("Client.from_credentials")), 2)
        self.assertTrue(self.modal.names("Sandbox.from_id"))  # found again by its id
        self.assertEqual(len(self.ran_commands()), 1)
        self.assertEqual(len(self.terminated()), 1)

    def test_a_launch_whose_answer_was_lost_is_sent_again_and_the_command_runs_once(self):
        self.runs()
        self.modal.fail_n["Sandbox.exec.launch.after"] = [self.exc.ConnectionError("down")]
        self.assertEqual(self.run_job().rc, 0)
        self.assertEqual(len(self.ran_commands()), 2)
        (sb,) = self.modal.sandboxes.values()
        self.assertEqual(len([a for a in sb.execs if "RUNCMD" in " ".join(a)]), 2)

    def test_an_outage_when_the_output_is_read_is_waited_out_too(self):
        self.runs()
        self.modal.fail_n["Sandbox.exec.tail"] = [self.exc.ConnectionError("down")] * 2
        ran = self.run_job()
        self.assertEqual((ran.rc, ran.has_result), (0, True))
        self.assertIn("job output", ran.log)

    def test_an_outage_that_outlasts_the_wait_cuts_the_job_short_and_its_sandbox_is_stuck(self):
        self.runs(hold=self.gate)
        self.modal.fail["Sandbox.exec.poll"] = self.exc.ConnectionError("down")
        self.modal.fail["Sandbox.terminate"] = modal_fakes.Error("down")
        ran = self.run_job(wall_s=1)
        self.assertEqual((ran.cut, ran.stuck), ("time_limit", True))

    def test_a_job_that_removes_the_commands_state_ends_at_once(self):
        def handler(sb, argv, workdir):
            if "RUNCMD" in " ".join(argv):
                sb.detached.clear()  # rm -rf /nsight/drive
                self.gate.wait(30)
            return 0, ""
        self.modal.exec_handler = handler
        ran = self.run_job(wall_s=600)
        self.assertEqual((ran.rc, ran.cut), (None, "lost"))

    def test_a_build_survives_an_outage_and_its_image_is_kept_without_the_commands_state(self):
        self.modal.exec_handler = lambda sb, argv, workdir: (
            (0, "built it\n") if "runtime/compile" in " ".join(argv) else (0, ""))
        self.modal.fail_n["Sandbox.exec.poll"] = [self.exc.ConnectionError("down")] * 2
        self.modal.fail_n["Sandbox.snapshot_filesystem"] = [self.exc.ConnectionError("down")]
        ran = self.compile(wall_s=60)
        self.assertTrue(ran.image.startswith("im-"))
        self.assertEqual(ran.log, "built it\n")
        (sb,) = self.modal.sandboxes.values()
        self.assertEqual(sb.detached, {})  # cleaned before the snapshot
        self.assertEqual(len(self.modal.names("Sandbox.snapshot_filesystem")), 2)

    def test_a_sandbox_that_ended_under_the_job_is_a_modal_error_not_a_wait_for_ever(self):
        self.modal.hang_exec = "RUNCMD"
        timer = threading.Timer(0.3, lambda: next(iter(self.modal.sandboxes.values())).terminate())
        timer.start()
        self.addCleanup(timer.cancel)
        with self.assertRaises(self.sdk_module.ModalError):
            self.run_job(wall_s=60)

    def test_the_wait_is_kept_by_the_wall_clock_so_a_sleeping_laptop_counts(self):
        self.modal.hang_exec = "RUNCMD"
        real = time.time
        offset = [0.0]
        with mock.patch.object(self.sdk_module.time, "time", lambda: real() + offset[0]):
            thread, out = self.in_background(wall_s=3600)
            self.until("launched", lambda: self.modal.names("Sandbox.exec.launch"))
            offset[0] = 4000  # the machine slept past the job's limit
            thread.join(20)
        (ran,) = out
        self.assertEqual(ran.cut, "time_limit")


class DetachScripts(unittest.TestCase):
    """The scripts the transport runs in a Sandbox, run by real bash in a directory of this host
    (the state directory is any path: DRIVE_STATE in a Sandbox)."""

    def setUp(self):
        from nsight_modal import sdk
        self.sdk = sdk
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.state = self.tmp / "nsight" / "drive"

    def script(self, script, op, *args):
        done = subprocess.run(["bash", "-c", script, "nsight-" + op, *map(str, args)],
                              capture_output=True, text=True, timeout=30)
        return done.returncode, done.stdout

    def launch(self, command):
        return self.script(self.sdk.DETACH_LAUNCH, "launch", self.state, self.tmp,
                           "bash", "-c", command)

    def poll(self):
        return self.script(self.sdk.DETACH_POLL, "poll", self.state)[1].strip()

    def until(self, answer, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and self.poll() != answer:
            time.sleep(0.05)
        self.assertEqual(self.poll(), answer)

    def test_a_command_runs_detached_and_its_status_and_output_are_read_back(self):
        self.assertEqual(self.launch("sleep 0.5; echo said it; pwd; exit 3"), (0, ""))
        self.assertEqual(self.poll(), "running")
        self.until("rc 3")
        _, out = self.script(self.sdk.DETACH_TAIL, "tail", self.state, 4096)
        self.assertEqual(out.splitlines(), ["said it", str(self.tmp)])

    def test_a_launch_sent_again_starts_nothing(self):
        self.launch("echo once >> %s/ran; sleep 0.3" % self.tmp)
        self.assertEqual(self.launch("echo twice >> %s/ran" % self.tmp), (0, ""))
        self.until("rc 0")
        self.assertEqual((self.tmp / "ran").read_text(), "once\n")

    def test_a_removed_state_is_lost(self):
        self.launch("sleep 30")
        self.until("running")
        subprocess.run(["rm", "-rf", str(self.state)], check=True)
        self.assertEqual(self.poll(), "lost")

    def test_a_process_that_died_without_its_status_is_lost(self):
        self.launch("sleep 30")
        # poll says running before the pid is written, so wait for the pid itself
        deadline = time.monotonic() + 10
        pid = self.state / "pid"
        while time.monotonic() < deadline and not (pid.is_file() and pid.read_text().strip()):
            time.sleep(0.05)
        os.kill(int(pid.read_text()), 9)
        self.until("lost")

    def test_clean_removes_the_state(self):
        self.launch("true")
        self.until("rc 0")
        self.script(self.sdk.DETACH_CLEAN, "clean", self.state)
        self.assertFalse(self.state.exists())

    def test_the_result_size_is_its_bytes_or_nothing(self):
        result = self.tmp / "result.tgz"
        self.assertEqual(self.script(self.sdk.RESULT_SIZE, "size", result), (0, ""))
        result.write_bytes(b"x" * 1234)
        self.assertEqual(self.script(self.sdk.RESULT_SIZE, "size", result)[1].strip(), "1234")


class Tools(SdkCase):
    """The tools bundle goes into an image: a Modal Volume upload keeps a symlink to a file as a
    copy of the file and skips a symlink to a directory, and the bundle is made of symlinks."""

    def bundle(self):
        path = self.tmp / "amd64.tar.gz"
        path.write_bytes(b"TGZ")
        return path

    def add(self, **kw):
        args = dict(image_id="im-env", bundle_tar=self.bundle(),
                    tags={"nsight-kind": "tools", "nsight-session": "s"}, stop=lambda: False)
        args.update(kw)
        return self.sdk.add_tools(**args)

    def commands(self, sb):
        """What ran in the Sandbox, the detached command by its own argv."""
        out = []
        for argv in sb.execs:
            if argv[3:4] == ("nsight-launch",):
                out.append(argv[6:])
            elif argv[:2] != ("bash", "-c"):
                out.append(argv)
        return out

    def test_the_bundle_is_unpacked_by_tar_in_a_sandbox_and_the_filesystem_kept_as_an_image(self):
        ran = self.add()
        (create,) = self.modal.names("Sandbox.create")
        self.assertEqual((create["image"].object_id, create.get("gpu"), create["cpu"],
                          create["memory"]), ("im-env", None, 2, 8192))
        self.assertEqual(create["tags"], {"nsight-kind": "tools", "nsight-session": "s"})
        self.assertIs(create["block_network"], True)
        sb = next(iter(self.modal.sandboxes.values()))
        self.assertEqual(sb.files["/nsight/tools.tgz"], b"TGZ")
        self.assertTrue(ran.image.startswith("im-") and ran.image != "im-env")
        (snap,) = self.modal.names("Sandbox.snapshot_filesystem")
        self.assertEqual(snap["ttl"], 7 * 24 * 3600)
        self.assertEqual(sb.detached, {})  # the image does not carry the command's state
        self.assertEqual(len(self.terminated()), 1)

    def test_the_tools_sandbox_unpacks_the_bundle_and_validates_nothing(self):
        """An offer says what is available; pin does not judge the environment. A job that
        needs something the image lacks fails with that command's own message."""
        import inspect
        self.add()
        sb = next(iter(self.modal.sandboxes.values()))
        self.assertEqual(self.commands(sb), [
            ("mkdir", "-p", "/nsight"), ("mkdir", "-p", "/opt/nsight-tools"),
            ("tar", "-xzf", "/nsight/tools.tgz", "-C", "/opt/nsight-tools"),
            ("mv", "/opt/nsight-tools/bin/ncu", "/opt/nsight-tools/bin/ncu-real"),
            ("chmod", "755", "/opt/nsight-tools/bin/ncu")])
        self.assertEqual(list(inspect.signature(self.sdk.add_tools).parameters),
                         ["image_id", "bundle_tar", "tags", "stop"])

    def test_a_bundle_that_will_not_unpack_raises_with_the_output_and_keeps_no_image(self):
        self.modal.exec_handler = lambda sb, argv, workdir: (
            (2, "tar: unexpected end of file\n") if argv[0] == "tar" else (0, ""))
        with self.assertRaises(self.sdk_module.ModalError) as e:
            self.add()
        self.assertIn("unexpected end of file", str(e.exception))
        self.assertEqual(self.modal.names("Sandbox.snapshot_filesystem"), [])
        self.assertEqual(len(self.terminated()), 1)

    def test_the_ncu_shim_goes_over_the_tools_ncu_before_the_image_is_kept(self):
        """A Sandbox cannot lock the GPU's clocks, ncu's default: the image's ncu asks for
        --clock-control none unless the caller names one, so no job does that itself."""
        self.add()
        sb = next(iter(self.modal.sandboxes.values()))
        self.assertEqual(sb.files["/opt/nsight-tools/bin/ncu"],
                         Path(self.sdk_module.NCU_SHIM).read_bytes())
        steps = [kw["argv"][0] if n == "Sandbox.exec" else n for n, kw in self.modal.calls
                 if n in ("Sandbox.exec", "Sandbox.copy_from_local",
                          "Sandbox.snapshot_filesystem")
                 and (n != "Sandbox.exec" or kw["argv"][0] != "bash")]
        self.assertEqual(steps[-4:], ["mv", "Sandbox.copy_from_local", "chmod",
                                      "Sandbox.snapshot_filesystem"])

    def test_a_bundle_without_ncu_fails_the_pin_naming_the_step(self):
        self.modal.exec_handler = lambda sb, argv, workdir: (
            (1, "mv: cannot stat 'ncu'\n") if argv[0] == "mv" else (0, ""))
        with self.assertRaises(self.sdk_module.ModalError) as e:
            self.add()
        self.assertIn("ncu shim", str(e.exception))
        self.assertIn("cannot stat", str(e.exception))
        self.assertEqual(self.modal.names("Sandbox.snapshot_filesystem"), [])
        self.assertEqual(len(self.terminated()), 1)

    def test_a_broker_that_is_stopping_ends_the_unpack_and_terminates_the_sandbox(self):
        self.modal.hang_exec = "tar"
        flag = threading.Event()
        threading.Timer(0.3, flag.set).start()
        with self.assertRaises(self.sdk_module.Stopped) as e:
            self.add(stop=flag.is_set)
        self.assertIn("stopping", str(e.exception))
        self.assertIsNotNone(e.exception.ran)
        self.assertEqual(len(self.terminated()), 1)


class ImageGone(SdkCase):
    """Modal cannot be asked whether an image exists; one it has expired is found when a Sandbox
    is started on it, and that is a distinct error."""

    def setUp(self):
        super().setUp()
        self.modal.expired.add("im-old")

    def test_every_sandbox_on_an_image_modal_does_not_have_raises_image_gone(self):
        bundle = self.tmp / "b.tgz"
        bundle.write_bytes(b"TGZ")
        for call in (lambda: self.compile(image_id="im-old"),
                     lambda: self.run_job(image_id="im-old"),
                     lambda: self.sdk.add_tools("im-old", bundle, {})):
            with self.assertRaises(self.sdk_module.ImageGone) as e:
                call()
            self.assertEqual(e.exception.status, 404)
        self.assertEqual(self.modal.sandboxes, {})

    def test_any_other_refusal_to_start_a_sandbox_is_not_image_gone(self):
        self.modal.fail["Sandbox.create"] = modal_fakes.ResourceExhaustedError("no capacity")
        with self.assertRaises(self.sdk_module.ModalError) as e:
            self.run_job(image_id="im-fine")
        self.assertNotIsInstance(e.exception, self.sdk_module.ImageGone)


class Resources(SdkCase):
    def test_environment_is_built_against_the_app_and_its_id_returned(self):
        image_id = self.sdk.build_environment("nvidia/cuda:12.8.1-devel-ubuntu24.04")
        self.assertTrue(image_id.startswith("im-"))
        self.assertEqual(self.modal.names("Image.from_registry")[0]["tag"],
                         "nvidia/cuda:12.8.1-devel-ubuntu24.04")

    def test_cancel_terminates_and_a_sandbox_modal_no_longer_has_is_gone(self):
        import modal
        sb = modal.Sandbox.create(tags={})
        self.assertTrue(self.sdk.cancel(sb.object_id))
        self.assertTrue(sb.terminated.is_set())
        self.modal.fail["Sandbox.from_id"] = modal_fakes.NotFoundError("no such Sandbox")
        self.assertTrue(self.sdk.cancel("sb-404"))

    def test_delete_image_deletes(self):
        self.sdk.delete_image("im-9")
        self.assertEqual(self.modal.deleted_images, ["im-9"])


class Errors(SdkCase):
    def test_errors_never_contain_the_token(self):
        for name, call in (
                ("Image.build", lambda: self.sdk.build_environment("x/y:1")),
                ("Sandbox.from_id", lambda: self.sdk.cancel(self.probe()))):
            self.modal.fail[name] = modal_fakes.Error(
                "failed with id %s and secret %s" % (TOKEN_ID, TOKEN_SECRET))
            with self.assertRaises(self.sdk_module.ModalError) as e:
                call()
            text = str(e.exception)
            self.assertNotIn(TOKEN_SECRET, text, name)
            self.assertNotIn(TOKEN_ID, text, name)
            self.assertIn("***", text, name)
            del self.modal.fail[name]

    def test_a_failure_asking_after_the_command_is_a_scrubbed_modal_error_and_terminates(self):
        self.modal.fail["Sandbox.exec.poll"] = modal_fakes.Error(
            "connection lost, token %s" % TOKEN_SECRET)
        with self.assertRaises(self.sdk_module.ModalError) as e:
            self.run_job()
        self.assertIn("connection lost", str(e.exception))
        self.assertNotIn(TOKEN_SECRET, str(e.exception))
        self.assertEqual(len(self.terminated()), 1)

    def test_status_comes_from_the_modal_error_class(self):
        for exc, status in ((modal_fakes.AuthError("x"), 401),
                            (modal_fakes.PermissionDeniedError("x"), 403),
                            (modal_fakes.NotFoundError("x"), 404),
                            (modal_fakes.ResourceExhaustedError("x"), 429),
                            (modal_fakes.Error("x"), None)):
            self.modal.fail["Image.build"] = exc
            with self.assertRaises(self.sdk_module.ModalError) as e:
                self.sdk.build_environment("x/y:1")
            self.assertEqual(e.exception.status, status, exc)


class Connection(SdkCase):
    """The client is made on first use and made again after the connection fails: a laptop that
    sleeps or loses its network must not leave the broker with a dead client."""

    def connects(self):
        return len(self.modal.names("Client.from_credentials"))

    def test_making_the_sdk_asks_nothing_of_modal(self):
        self.assertEqual(self.modal.calls, [])

    def test_the_first_call_connects_once_and_later_calls_reuse_the_client(self):
        self.sdk.cancel(self.probe())
        self.sdk.cancel(self.probe())
        self.assertEqual(self.connects(), 1)
        self.assertEqual(len(self.modal.names("App.lookup")), 1)

    def test_a_connection_failure_is_followed_by_a_new_client(self):
        self.sdk.cancel(self.probe())
        self.modal.fail["Sandbox.from_id"] = sys.modules["modal"].exception.ConnectionError("down")
        with self.assertRaises(self.sdk_module.ModalError):
            self.sdk.cancel(self.probe())
        del self.modal.fail["Sandbox.from_id"]
        self.sdk.cancel(self.probe())
        self.assertEqual(self.connects(), 2)

    def test_another_failure_keeps_the_client(self):
        self.sdk.cancel(self.probe())
        self.modal.fail["Sandbox.from_id"] = sys.modules["modal"].exception.InvalidError("no")
        with self.assertRaises(self.sdk_module.ModalError):
            self.sdk.cancel(self.probe())
        del self.modal.fail["Sandbox.from_id"]
        self.sdk.cancel(self.probe())
        self.assertEqual(self.connects(), 1)

    def test_a_failed_connect_is_not_remembered(self):
        self.modal.fail["Client.from_credentials"] = OSError("network is unreachable")
        with self.assertRaises(self.sdk_module.ModalError):
            self.sdk.cancel(self.probe())
        del self.modal.fail["Client.from_credentials"]
        self.sdk.cancel(self.probe())
        self.assertEqual(self.connects(), 2)


if __name__ == "__main__":
    unittest.main()
