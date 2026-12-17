#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The wire contract of the local broker: the Broker on the Local substrate and the fake
podman, over its socket (the other half of tests/test_wire_contract.py, whose Transport tests
it runs too).
"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

LOCAL = Path(__file__).resolve().parent.parent
HOST = LOCAL / "host"
REPO_ROOT = LOCAL.parents[1]
sys.path.insert(0, str(REPO_ROOT / "libexec"))
sys.path.insert(0, str(HOST))
sys.path.insert(0, str(REPO_ROOT / "tests"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import nsight_local.broker  # noqa: E402
import nsightbrokers.server  # noqa: E402
from local_fakes import (  # noqa: E402
    FAKE_PODMAN, FAKE_SMI, GPU_LINE, IMAGE_ID, REF, RUN_DIGEST)
from test_wire_contract import (  # noqa: E402
    Transport, exchange, make_clone, normalize)


class LocalWire(Transport, unittest.TestCase):
    """The local broker on the fake podman, over its socket."""

    PIN = {"digest": "sha256:" + "ab" * 32, "gpu": "h100-80gb-hbm3", "home_kib": 12,
           "image": "nvcr.io/nvidia/cuda@sha256:" + "ab" * 32,
           "reference": "nvcr.io/nvidia/cuda:13.0-devel", "cuda_arch": "90",
           "cpu_arch": "neoverse-v2", "tools": "k1"}

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.tmp = Path(d.name).resolve()
        self.clone = make_clone(self.tmp / "clone", "local")
        platform = "linux/" + {"x86_64": "amd64", "aarch64": "arm64"}.get(
            os.uname().machine, os.uname().machine)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for name, text in (("podman", FAKE_PODMAN), ("nvidia-smi", FAKE_SMI)):
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        (self.bin / "gpus.txt").write_text(GPU_LINE + "\n")
        self.fake({})
        home = self.tmp / "home"
        self.env_record = home / "sessions" / "s1" / "environment.json"
        self.env_record.parent.mkdir(parents=True)
        self.env_record.write_text(json.dumps(
            {"reference": REF, "tools": "k1"}))
        self.data = self.tmp / "data"
        self.data.mkdir()
        self.host_json = home / "sessions" / "s1" / "host.json"
        self.host_json.write_text(json.dumps(
            {"name": "s1", "mounts": [{"host": str(self.data), "container": "/data"}]}))
        self.tools_root = home / "tools"
        (self.tools_root / "k1" / platform.split("/")[-1] / "bin").mkdir(parents=True)
        self.state = self.tmp / "state"
        self.broker = nsight_local.broker.local_broker(
            "s1", self.clone, self.state, podman=str(self.bin / "podman"),
            nvidia_smi=str(self.bin / "nvidia-smi"), cdi_specs=(str(self.tmp / "cdi.json"),),
            host_json=self.host_json, env_record=self.env_record, tools_root=self.tools_root,
            no_gpu=True)
        self.broker.settle()
        self.broker.substrate.poll_s = 0.05  # only a speed-up
        self.addCleanup(self.broker.close)
        self.sock = self.tmp / "b.sock"
        self.serve(self.sock)

    def fake(self, cfg):
        (self.bin / "fake.json").write_text(json.dumps(
            dict({"id": IMAGE_ID, "digests": [RUN_DIGEST]}, **cfg)))

    def serve(self, path):
        server = nsightbrokers.server.bind(path, self.broker, "test")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def call(self, request):
        return json.loads(exchange(self.sock, json.dumps(request).encode() + b"\n"))

    def n(self, value):
        return normalize(value, self.tmp)

    def pin(self, gpu="h100-80gb-hbm3"):
        """Pin and wait until the image is prepared; the final (pinned) answer."""
        deadline = time.monotonic() + 30
        while True:
            r = self.call({"op": "pin", "gpu": gpu})
            if r.get("state") != "preparing":
                assert r.get("state") == "pinned", r
                return r
            assert time.monotonic() < deadline, "the pin never finished preparing"
            time.sleep(0.02)

    def pinned_first(self):
        if not (self.state / "pin.json").exists():
            self.pin()

    def wait(self, job_id, timeout=30):
        r = self.call({"op": "wait", "id": job_id, "timeout_s": timeout})
        self.assertEqual(r["state"], "finished", r)
        return r["summary"]

    def submit_wait(self, argv, **kw):
        r = self.call(self.job(run={"argv": argv}, **kw))
        self.assertTrue(r["ok"], r)
        return self.wait(r["id"])

    def test_describe_before_pin(self):
        r = self.call({"op": "describe"})
        self.assertEqual(r, {
            "ok": True, "kind": "local", "session": "s1", "environment": REF,
            "gpus": ["h100-80gb-hbm3"],
            "max_time_min": 60, "max_build_min": 120, "memory": None, "cpus": None,
            "pinned": None})

    def test_describe_after_pin(self):
        self.pin()
        r = self.call({"op": "describe"})
        self.assertEqual(r["kind"], "local")  # disagreement 1
        self.assertNotIn("image", r)
        self.assertEqual(r["pinned"], dict(self.PIN, state="pinned"))

    def test_pin_protocol(self):
        first = self.call({"op": "pin", "gpu": "h100-80gb-hbm3"})
        self.assertEqual(first, {"ok": True, "kind": "local", "state": "preparing",
                                 "gpu": "h100-80gb-hbm3"})
        done = self.pin()
        self.assertEqual(done, dict(self.PIN, ok=True, kind="local", state="pinned"))
        # disagreement 2: an `image` in the request is ignored, not compared. Every pin
        # prepares the image anew (pulls what the reference names now).
        self.assertEqual(self.call({"op": "pin", "gpu": "h100-80gb-hbm3", "image": "other"}),
                         first)
        self.assertEqual(self.pin(), done)
        pin_json = json.loads((self.state / "pin.json").read_text())
        self.assertEqual(pin_json, self.PIN)
        error = self.call({"op": "pin", "gpu": "a100"})
        self.assertEqual(self.n(error), {"ok": False, "error": (
            "this session is pinned to h100-80gb-hbm3 with image %s; only the operator can "
            "change it (remove <TMP>/state/pin.json)" % self.PIN["image"])})

    def test_pin_refusals(self):
        for gpu in ("h100\n", 7, None, "a100"):
            with self.subTest(gpu=gpu):
                r = self.call({"op": "pin", "gpu": gpu})
                self.assertFalse(r["ok"])
                self.assertEqual(sorted(r), ["error", "ok"])
        self.assertEqual(self.call({"op": "pin", "gpu": "a100"})["error"], (
            "gpu 'a100' is not offered here; choose from h100-80gb-hbm3"))
        self.assertEqual(self.call({"op": "pin", "gpu": "h100\n"})["error"], (
            "gpu 'h100\\n' is not offered here; choose from h100-80gb-hbm3"))

    def test_pin_while_preparing_and_submit_before_it_is_done(self):
        release = self.tmp / "release"
        self.fake({"pull_wait": str(release)})
        self.assertEqual(self.call({"op": "pin", "gpu": "h100-80gb-hbm3"})["state"],
                         "preparing")
        self.assertEqual(self.call({"op": "pin", "gpu": "h100-80gb-hbm3"})["state"],
                         "preparing")
        self.assertEqual(self.call({"op": "pin", "gpu": "a100"})["error"], (
            "this session's image is being prepared for h100-80gb-hbm3"))
        self.assertEqual(self.call(self.job()), {
            "ok": False, "error": "the image is still being prepared; run nsight-run pin again "
                                  "until it is pinned"})
        release.write_text("go")
        self.assertEqual(self.pin()["state"], "pinned")

    def test_submit_before_pin(self):
        self.assertEqual(self.call(self.job()), {
            "ok": False, "error": "no GPU is pinned for this session yet; pin one first "
                                  "(nsight-run pin --kind local <gpu>)"})

    def test_a_stopping_broker_refuses(self):
        self.pin()
        self.broker.close()
        self.assertEqual(self.call(self.job()), {
            "ok": False, "error": "the broker is stopping"})

    def test_a_missing_input_is_a_rejected_job(self):
        self.pin()
        r = self.call(self.job(inputs=["nope.cu"]))
        self.assertEqual(r, {"ok": True, "id": "j0001"})
        summary = self.wait("j0001")
        self.assertEqual((summary["outcome"], summary["exit_code"], summary["files"]),
                         ("rejected", 76, []))
        self.assertEqual(summary["reason"], "the tree (working tree) could not be staged: "
                                            "input does not exist: nope.cu")

    def test_submit_wait_and_ignored_fields(self):
        self.pin()
        # disagreement 3: cpu, tools and image are accepted and ignored
        r = self.call(self.job(run={"argv": ["bash", "-c", "echo hi"]}, cpu="x",
                               tools="../x", image="zz"))
        self.assertEqual(r, {"ok": True, "id": "j0001"})
        busy = self.call(self.job())
        self.assertEqual(busy, {"ok": False, "error":
                                "job j0001 is still in progress; wait for it first"})
        w = self.call({"op": "wait", "id": "j0001", "timeout_s": 30})
        self.assertEqual(sorted(w), ["id", "ok", "state", "submitted", "summary"])
        summary = self.n(w)["summary"]
        run = summary["sides"][0]["runs"][0]
        self.assertIsInstance(run.pop("seconds"), float)
        log = "out/.nsight-job/j0001/runs/tree/r1/"
        self.assertEqual(summary, {
            "exit_code": 0, "id": "j0001", "out": "out", "outcome": "ok",
            "files": [log + "log", log + "rc", log + "seconds"],
            "job": {"kind": "local", "gpu": "h100-80gb-hbm3", "image": self.PIN["image"],
                    "node": "<node>", "total_s": "<time>"},
            "sides": [{"side": "tree", "runs": [{"round": 1, "exit_code": 0, "log": log + "log",
                                                 "tail": ["hi"]}]}]})
        again = self.call({"op": "wait", "id": "j0001", "timeout_s": 1})
        self.assertEqual(again["state"], "finished")
        record = json.loads((self.state / "jobs" / "j0001.json").read_text())
        self.assertEqual(sorted(record), ["handle", "id", "request", "state", "submitted",
                                          "summary"])
        self.assertEqual(record["request"], {
            "trees": [{}], "inputs": [], "build": None, "argv": ["bash", "-c", "echo hi"],
            "rounds": 1, "out": "out", "time_min": None})
        self.assertEqual(self.call(self.job()), {"ok": True, "id": "j0002"})
        self.wait("j0002")

    def test_a_failing_job_summary(self):
        self.pin()  # disagreement 4: exit_code is the job's own code
        summary = self.n(self.submit_wait(["bash", "-c", "exit 3"]))
        self.assertEqual((summary["outcome"], summary["exit_code"], summary["failed"]),
                         ("code_failure", 3, {"side": "tree", "phase": "run", "round": 1}))
        self.assertEqual(summary["sides"][0]["runs"][0]["exit_code"], 3)

    def test_an_infrastructure_failure_summary(self):
        self.pin()
        self.fake({"run_fails": True})
        summary = self.n(self.submit_wait(["true"]))
        # The container never started: no run left a record, so no side reports a run.
        self.assertEqual(sorted(summary), ["cause", "exit_code", "files", "id", "job", "out",
                                           "outcome", "reason", "sides"])
        self.assertEqual(summary["cause"], "infra")
        self.assertEqual((summary["outcome"], summary["exit_code"]), ("infra_failure", 75))
        self.assertEqual(summary["reason"], "the run phase's container failed (podman exit "
                                            "126): Error: crun: cannot start the container")

    def test_a_rejected_job_summary(self):
        self.pin()
        summary = self.n(self.submit_wait(["true"], inputs=["nope.cu"]))
        self.assertEqual(sorted(summary), ["cause", "exit_code", "files", "id", "job",
                                           "outcome", "reason"])

    def test_wait_errors_and_disk_records(self):
        self.pin()
        self.assertEqual(self.call({"op": "wait", "id": "j9999", "timeout_s": 1}),
                         {"ok": False, "error": "no job 'j9999'"})
        # a non-string id is "no job"
        self.assertEqual(self.call({"op": "wait", "id": ["a"], "timeout_s": 1}),
                         {"ok": False, "error": "no job ['a']"})
        self.assertEqual(self.call({"op": "wait"}), {"ok": False, "error": "no job None"})
        jobs = self.state / "jobs"
        (jobs / "j0050.json").write_text(json.dumps({"id": "j0050", "state": "running"}))
        (jobs / "j0051.json").write_text(json.dumps({"id": "j0051", "summary": None}))
        (jobs / "j0052.json").write_text("{not json")
        (jobs / "j0053.json").write_text(json.dumps({"id": "j0053", "summary": {"x": 1}}))
        for j in ("j0050", "j0051", "j0052"):
            self.assertEqual(self.call({"op": "wait", "id": j, "timeout_s": 1}),
                             {"ok": False, "error": "no job %r" % j})
        self.assertEqual(self.call({"op": "wait", "id": "j0053", "timeout_s": 1}),
                         {"ok": True, "id": "j0053", "state": "finished",
                          "summary": {"x": 1}})
        # an id that is not a job id never reaches the disk
        self.assertEqual(self.call({"op": "wait", "id": "../pin", "timeout_s": 1}),
                         {"ok": False, "error": "no job '../pin'"})
        self.assertEqual(self.call({"op": "wait", "id": "j0053\n", "timeout_s": 1}),
                         {"ok": False, "error": "no job 'j0053\\n'"})


if __name__ == "__main__":
    unittest.main()
