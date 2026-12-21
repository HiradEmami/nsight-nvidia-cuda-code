#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Modal session broker (nsight_modal.broker.modal_broker: the core's Broker on the Modal
substrate): describe, pin and the submit gate, over the real transport and the stub `modal`
(modal_fakes.py).
"""
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import git

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path[:0] = [str(HERE), str(HERE.parent / "host"), str(REPO / "libexec")]
import modal_fakes  # noqa: E402
from nsightbrokers.broker import Broker  # noqa: E402
from modal_fakes import TOKEN_ID, TOKEN_SECRET  # noqa: E402

REFERENCE = "nvidia/cuda:12.8.1-devel-ubuntu24.04"
TOOLS = "nsys-2026.5.1-ncu-2026.1.1-ccache-4.10.2"


class Base(unittest.TestCase):
    environment = {"reference": REFERENCE, "tools": TOOLS}

    def setUp(self):
        self.modal = modal_fakes.install_fake_modal(self)
        from nsight_modal import broker as modal_broker, sdk, substrate
        from nsightbrokers.wire import BadRequest
        self.mb, self.sub, self.BadRequest = modal_broker, substrate, BadRequest
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.clone = self.root / "clone"
        self.clone.mkdir()
        git(self.clone, "init", "-q")
        (self.clone / "k.cu").write_text("kernel\n")
        git(self.clone, "add", ".")
        git(self.clone, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "init")
        self.home = self.root / "home"
        self.home.mkdir()
        self.env_record = self.home / "environment.json"
        self.write_environment(self.environment)
        self.nsight_home = self.root / "nsighthome"
        self.bundle = self.nsight_home / "tools" / TOOLS / "amd64.tar.gz"  # what `make build` makes
        self.bundle.parent.mkdir(parents=True)
        self.bundle.write_bytes(b"TGZ")
        self.state = self.root / "state"
        self.state.mkdir()
        self.transport = sdk.ModalSdk(TOKEN_ID, TOKEN_SECRET)
        self.addCleanup(self.transport.close)
        self.broker = self.make_broker()

    def make_broker(self, host_json=None):
        broker = self.mb.modal_broker("s1", self.clone, self.transport, self.state,
                                      nsight_home=self.nsight_home, env_record=self.env_record,
                                      host_json=host_json or self.home / "host.json")
        broker.settle()
        broker.substrate.pin_wait_s = 0.3
        return broker

    def write_environment(self, record):
        if record is None:
            self.env_record.unlink(missing_ok=True)
        else:
            self.env_record.write_text(json.dumps(record))

    def pin(self, gpu="l4"):
        return self.broker.handle({"op": "pin", "gpu": gpu})

    def pin_done(self, gpu="l4"):
        for _ in range(100):
            answer = self.pin(gpu)
            if answer["state"] == "pinned":
                return answer
            time.sleep(0.05)
        self.fail("the pin never finished: %s" % answer)

    def job(self, **kw):
        request = {"op": "submit", "trees": [{}], "run": {"argv": ["true"]}}
        request.update(kw)
        return request

    def audit(self):
        path = self.state / "audit.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() \
            else []

    def note_text(self):
        path = self.state / "broker.log"
        return path.read_text() if path.exists() else ""

    def state_text(self):
        return "".join(p.read_text(errors="replace") for p in self.state.rglob("*")
                       if p.is_file())


class Ping(Base):
    def test_describe_lists_the_gpus_with_prices_and_the_limits(self):
        r = self.broker.handle({"op": "describe"})
        self.assertEqual((r["ok"], r["kind"], r["session"]), (True, "modal", "s1"))
        self.assertEqual(r["gpus"], sorted(["t4", "l4", "a10", "l40s", "a100-40gb", "a100-80gb",
                                            "h100", "h200", "b200"]))
        self.assertEqual(r["prices"]["l4"], 0.000222 * 3)  # a Sandbox bills at 3x list
        # what an operator chooses from: each GPU's CUDA architecture, and the CPU the builds target
        self.assertEqual(r["cuda_arch"]["l4"], "89")
        self.assertEqual(r["cuda_arch"]["b200"], "100")
        self.assertEqual(r["cpu_arch"], "x86-64-v3")
        self.assertEqual(set(r["cuda_arch"]), set(r["gpus"]))
        self.assertEqual(r["max_time_min"], 1440)
        # a job with no time_min runs an hour at most, not the day a Sandbox could live
        self.assertEqual(r["default_time_min"], 60)
        self.assertEqual(r["max_output_bytes"], self.broker.substrate.max_out)
        self.assertEqual(r["max_build_min"], self.sub.COMPILE_WAIT_S // 60)

    def test_describe_names_the_environment_and_no_pin_yet(self):
        r = self.broker.handle({"op": "describe"})
        self.assertEqual((r["environment"], r["pinned"]), (REFERENCE, None))

    def test_describe_without_an_environment_record_says_none(self):
        self.write_environment(None)
        self.assertIsNone(self.broker.handle({"op": "describe"})["environment"])


class Pin(Base):
    def test_unknown_gpu_is_refused_listing_the_offer(self):
        with self.assertRaises(self.BadRequest) as e:
            self.pin("zz")
        self.assertEqual(str(e.exception), "gpu 'zz' is not offered here; choose from a10, "
                         "a100-40gb, a100-80gb, b200, h100, h200, l4, l40s, t4")

    def test_a_gpu_name_that_is_not_a_name_is_refused(self):
        for bad in ("L4", "", 7, None, "../x"):
            with self.assertRaises(self.BadRequest, msg=repr(bad)):
                self.broker.handle({"op": "pin", "gpu": bad})

    def test_pin_without_an_environment_record_says_how_to_make_one(self):
        self.write_environment(None)
        with self.assertRaises(self.BadRequest) as e:
            self.pin()
        self.assertIn("nsight session config s1 set environment", str(e.exception))

    def test_pin_answers_preparing_while_the_image_builds_then_pinned(self):
        self.modal.build_gate = threading.Event()
        first = self.pin()
        self.assertEqual((first["ok"], first["state"], first["gpu"]), (True, "preparing", "l4"))
        self.assertFalse((self.state / "pin.json").exists())
        self.modal.build_gate.set()
        done = self.pin_done()
        self.assertEqual((done["state"], done["gpu"], done["reference"], done["platform"]),
                         ("pinned", "l4", REFERENCE, "linux/amd64"))
        self.assertTrue(done["image"].startswith("im-"))
        self.assertEqual(done["digest"], done["image"])
        self.assertEqual(json.loads((self.state / "pin.json").read_text())["image"], done["image"])
        self.assertEqual(self.broker.handle({"op": "describe"})["pinned"]["image"], done["image"])
        self.assertEqual(self.audit()[-1]["event"], "pin")

    def test_a_second_pin_while_the_image_builds_starts_no_second_build(self):
        self.modal.build_gate = threading.Event()
        self.pin()
        self.pin()
        self.pin()
        self.modal.build_gate.set()
        self.pin_done()
        self.assertEqual(len(self.modal.names("Image.build")), 1)

    def test_pinning_again_to_the_same_gpu_and_environment_builds_nothing_more(self):
        self.pin_done()
        again = self.pin()
        self.assertEqual(again["state"], "pinned")
        self.assertEqual(len(self.modal.names("Image.build")), 1)

    def test_a_pin_to_another_gpu_is_refused_once_pinned(self):
        self.pin_done("l4")
        with self.assertRaises(self.BadRequest) as e:
            self.pin("h100")
        self.assertIn("pinned to l4", str(e.exception))
        self.assertIn(str(self.state / "pin.json"), str(e.exception))

    def test_a_new_environment_is_built_by_the_next_pin_of_the_same_gpu(self):
        self.pin_done()
        self.write_environment({"reference": "nvidia/cuda:13.0.0-devel-ubuntu24.04",
                                "tools": TOOLS})
        done = self.pin_done()
        self.assertEqual(done["reference"], "nvidia/cuda:13.0.0-devel-ubuntu24.04")
        self.assertEqual(len(self.modal.names("Image.build")), 2)

    def test_the_pinned_image_is_the_environment_with_the_tools_bundle_unpacked_in_it(self):
        done = self.pin_done()
        (tools,) = [c for c in self.modal.names("Sandbox.create")
                    if c["tags"].get("nsight-kind") == "tools"]
        base = done["base"]
        self.assertEqual(tools["image"].object_id, base)  # the tools go onto the environment's
        self.assertNotEqual(done["image"], base)
        self.assertEqual((done["digest"], done["tools"]), (done["image"], TOOLS))
        self.assertEqual(tools["tags"], {"nsight-kind": "tools", "nsight-session": "s1",
                                         "nsight-job": "pin"})
        sb = [s for s in self.modal.sandboxes.values() if s.tags.get("nsight-kind") == "tools"][0]
        self.assertEqual(sb.files["/nsight/tools.tgz"], b"TGZ")
        self.assertEqual(json.loads((self.state / "pin.json").read_text())["base"], base)

    def test_the_pin_records_the_gpus_cuda_architecture_and_the_cpu_target(self):
        done = self.pin_done("l4")
        self.assertEqual((done["cuda_arch"], done["cpu_arch"]), ("89", "x86-64-v3"))
        record = json.loads((self.state / "pin.json").read_text())
        self.assertEqual((record["cuda_arch"], record["cpu_arch"]), ("89", "x86-64-v3"))

    def test_another_gpu_pins_with_its_own_architecture(self):
        self.assertEqual(self.pin_done("h100")["cuda_arch"], "90")

    def test_pin_judges_nothing_about_the_environment_and_needs_no_gpu(self):
        self.pin_done()
        tools_box = [s for s in self.modal.sandboxes.values()
                     if s.tags.get("nsight-kind") == "tools"][0]
        launched = [a[6:] for a in tools_box.execs if a[3:4] == ("nsight-launch",)]
        self.assertEqual(launched, [("tar", "-xzf", "/nsight/tools.tgz", "-C", "/opt/nsight-tools")])
        self.assertIsNone(tools_box.kwargs.get("gpu"))

    def test_pin_without_a_tools_record_or_bundle_is_refused_naming_make_build(self):
        self.write_environment({"reference": REFERENCE})
        with self.assertRaises(self.BadRequest) as e:
            self.pin()
        self.assertIn("names no tools bundle", str(e.exception))
        self.write_environment(self.environment)
        self.bundle.unlink()
        with self.assertRaises(self.BadRequest) as e:
            self.pin()
        self.assertIn("is not on the host", str(e.exception))
        self.assertIn("make build", str(e.exception))
        self.assertEqual(self.modal.names("Image.build"), [])  # nothing was built

    def test_a_new_tools_bundle_is_put_in_the_image_by_the_next_pin(self):
        self.pin_done()
        other = self.nsight_home / "tools" / "tools-2" / "amd64.tar.gz"
        other.parent.mkdir(parents=True)
        other.write_bytes(b"TGZ2")
        self.write_environment({"reference": REFERENCE, "tools": "tools-2"})
        done = self.pin_done()
        self.assertEqual(done["tools"], "tools-2")
        tools_boxes = [s for s in self.modal.sandboxes.values() if s.tags.get("nsight-kind") == "tools"]
        self.assertEqual(len(tools_boxes), 2)

    def test_a_tools_sandbox_the_broker_cannot_stop_is_noted(self):
        from unittest import mock
        from nsight_modal import sdk
        self.modal.fail["Sandbox.terminate"] = modal_fakes.Error("network down")
        with mock.patch.object(sdk, "TERMINATE_BACKOFF_S", 0):
            self.pin_done()
        self.assertIn("could not be stopped", self.note_text())

    def test_a_failed_build_is_reported_without_the_token_and_the_next_pin_tries_again(self):
        self.modal.fail["Image.build"] = modal_fakes.Error(
            "registry said no, token %s" % TOKEN_SECRET)
        with self.assertRaises(self.BadRequest) as e:
            for _ in range(100):
                self.pin()
                time.sleep(0.05)
        self.assertIn("registry said no", str(e.exception))
        self.assertNotIn(TOKEN_SECRET, str(e.exception))
        self.assertNotIn(TOKEN_SECRET, self.state_text())
        del self.modal.fail["Image.build"]
        self.assertEqual(self.pin_done()["state"], "pinned")


class Submit(Base):
    def test_submit_without_a_pin_is_refused(self):
        with self.assertRaises(self.BadRequest) as e:
            self.broker.handle(self.job())
        self.assertIn("no GPU is pinned", str(e.exception))
        self.assertIn("nsight-run pin --kind modal", str(e.exception))

    def test_submit_after_the_environment_changed_asks_for_a_new_pin(self):
        self.pin_done()
        self.write_environment({"reference": "other/image:1", "tools": TOOLS})
        with self.assertRaises(self.BadRequest) as e:
            self.broker.handle(self.job())
        self.assertIn("job environment changed since the GPU was pinned", str(e.exception))
        self.assertIn("nsight-run pin --kind modal l4", str(e.exception))

    def test_submit_after_the_tools_bundle_changed_asks_for_a_new_pin(self):
        self.pin_done()
        for record in ({"reference": REFERENCE}, {"reference": REFERENCE, "tools": "tools-2"}):
            with self.subTest(record=record):
                self.write_environment(record)
                with self.assertRaises(self.BadRequest) as e:
                    self.broker.handle(self.job())
                self.assertIn("job environment changed since the GPU was pinned",
                              str(e.exception))
                self.assertIn("nsight-run pin --kind modal l4", str(e.exception))

    def test_submit_needs_no_tools_bundle_on_the_host_once_pinned(self):
        self.pin_done()
        self.bundle.unlink()  # the pinned image holds the tools
        with mock.patch.object(Broker, "run_job"):
            self.assertTrue(self.broker.handle(self.job())["ok"])

    def test_submit_refuses_host_mounts(self):
        self.pin_done()
        (self.home / "host.json").write_text(json.dumps(
            {"mounts": [{"host": str(self.root), "container": "/data"}]}))
        with self.assertRaises(self.BadRequest) as e:
            self.broker.handle(self.job())
        self.assertIn("take no host mounts", str(e.exception))
        self.assertIn("ask the operator to drop them", str(e.exception))

    def test_a_build_alone_with_mounts_is_not_refused(self):
        self.pin_done()
        (self.home / "host.json").write_text(json.dumps(
            {"mounts": [{"host": str(self.root), "container": "/data"}]}))
        with mock.patch.object(Broker, "run_job"):
            self.assertTrue(self.broker.handle(self.job(run=None, build="make"))["ok"])

    def test_an_invalid_request_is_refused_by_the_shared_check(self):
        self.pin_done()
        with self.assertRaises(self.BadRequest):
            self.broker.handle(self.job(trees=[{"commit": "nothex"}]))

    def test_submit_allocates_a_job_records_it_and_starts_it_on_a_thread(self):
        pin = self.pin_done()
        started = threading.Event()
        seen = {}

        def run_job(job_id, job, pin_, context):
            seen.update(job_id=job_id, job=job, pin=pin_)
            started.set()
        with mock.patch.object(Broker, "run_job", side_effect=run_job):
            answer = self.broker.handle(self.job(rounds=3))
        self.assertEqual(answer, {"ok": True, "id": "j0001"})
        self.assertTrue(started.wait(5))
        self.assertEqual((seen["job_id"], seen["pin"].tools, seen["job"]["rounds"]),
                         ("j0001", TOOLS, 3))
        self.assertEqual(seen["pin"].image, pin["image"])
        record = json.loads((self.state / "jobs" / "j0001.json").read_text())
        self.assertEqual((record["state"], record.get("handle")), ("submitted", None))
        self.assertEqual([e["event"] for e in self.audit()], ["pin", "submit"])

    def test_one_job_at_a_time(self):
        self.pin_done()
        with mock.patch.object(Broker, "run_job"):
            self.broker.handle(self.job())
            with self.assertRaises(self.BadRequest) as e:
                self.broker.handle(self.job())
        self.assertIn("j0001 is still in progress", str(e.exception))


class Restart(Base):
    def test_a_job_a_dead_broker_left_unfinished_is_finished_as_stopped(self):
        (self.state / "jobs").mkdir(exist_ok=True)
        (self.state / "jobs" / "j0003.json").write_text(json.dumps(
            {"id": "j0003", "state": "submitted", "request": {}, "submitted": 1.0}))
        broker = self.make_broker()
        r = broker.handle({"op": "wait", "id": "j0003", "timeout_s": 1})
        self.assertEqual(r["state"], "finished")
        import nsight_jobs
        self.assertEqual((r["summary"]["outcome"], r["summary"]["cause"]),
                         (nsight_jobs.INFRA_FAILURE, nsight_jobs.CAUSE_BROKER_STOPPING))
        self.assertIn("the broker stopped before the job finished", r["summary"]["reason"])
        self.assertEqual(broker.seq, 3)


if __name__ == "__main__":
    unittest.main()
