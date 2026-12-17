#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Golden test of the broker wire contract: what every broker built on the shared framework
(nsightbrokers.broker, server, validate) answers, through the real unix socket, with the exact key
sets and error strings.

Transport is the part every substrate's wire test mixes in: the framing, unknown ops, the
transport constants (broker MAX_WAIT_S, client POLL_S and BROKER_TIMEOUT_S, Handler.timeout,
MAX_HANDLERS) with the busy and no-request-in-time answers, and the request's refusals
(nsightbrokers.request, one check on every kind). FakeWire runs it on the test fake
(fake_substrate.py) and adds the job's life on the fake: describe, pin, submit, wait, the
summaries and the job records.

Each substrate's own wire test pins its describe, its pin and its pin refusals, submit before a
pin, and a wait for an unknown job. Local's also submits jobs and pins their summaries;
Modal's does not.

Where substrates differ, numbered as their wire tests cite them. A difference is recorded so
that a change to it is deliberate, not because it is endorsed:
  1  describe: a remote substrate carries its gateway's or service's offer beside the fields every
     kind answers (kind, gpus, environment, pinned, max_time_min, max_build_min).
  2  pin: all ignore a request's `image` and take the environment from the host record; a
     substrate whose preparation takes long answers "preparing" first (pin_wait_s).
  3  submit: a request's `cpu`, `tools` and `image` are accepted and ignored.
  4  the summary is nsightbrokers.jobspec's on every kind; its `job` facts are the substrate's.

Not pinned here: the client's wrapping of errors, which is nsight-run's (tests/test_nsight_run.py),
and the MAX_WAIT_S clamp itself, which would take 600 s to run; only the constant is pinned.

Ids are deterministic (j0001, ...); times, host names and temp paths are normalized.

This file builds its own fixtures (a clone, the fake substrate).
"""
import json
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import git, load_script

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "libexec"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import nsight_jobs  # noqa: E402
import fake_substrate  # noqa: E402
from nsightbrokers import broker, budget, server  # noqa: E402
from nsightbrokers import request as job_request  # noqa: E402

nsight_run = load_script(REPO_ROOT / "libexec" / "nsight-run", "wire_contract_nsight_run")

VOLATILE = {"submitted": "<time>", "total_s": "<time>", "elapsed_s": "<time>",
            "node": "<node>", "frontend": "<frontend>"}


def normalize(value, tmp):
    """Replace times, the host's node name and temp paths, recursively."""
    if isinstance(value, dict):
        return {k: VOLATILE[k] if k in VOLATILE and not isinstance(v, (dict, list))
                else normalize(v, tmp) for k, v in value.items()}
    if isinstance(value, list):
        return [normalize(v, tmp) for v in value]
    if isinstance(value, str):
        for t in sorted({str(tmp), str(Path(tmp).resolve())}, key=len, reverse=True):
            value = value.replace(t, "<TMP>")
    return value


def exchange(path, payload, half_close=False):
    """Send raw bytes to the socket and return the answer line, undecoded."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(60)
    try:
        s.connect(str(path))
        s.sendall(payload)
        if half_close:
            s.shutdown(socket.SHUT_WR)
        data = b""
        while not data.endswith(b"\n"):
            chunk = s.recv(1 << 16)
            if not chunk:
                break
            data += chunk
        return data
    finally:
        s.close()


def make_clone(path, kind):
    path.mkdir()
    git(path, "init", "-q")
    (path / ".gitignore").write_text("build/\n")
    (path / "src").mkdir()
    (path / "src" / "k.cu").write_text("kernel\n")
    (path / "gate.sh").write_text("mkdir -p out && echo gated > out/x.txt\n")
    git(path, "add", ".")
    git(path, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "init")
    (path / "new.cu").write_text("untracked but not ignored\n")
    (path / ".nsight").mkdir()
    (path / ".nsight" / "session.yaml").write_text(
        "schema: 1\nsubstrate:\n  kind: %s\nenvironment: env:1\n" % kind)
    return path


class Transport:
    """Framing, envelope and the shared request validation: the same on every broker
    (nsightbrokers.server.Handler and nsightbrokers.request.check_request). The fixtures provide `call`, `sock`,
    `broker`, `clone`, `pinned_first()` and `serve(path)`."""

    def test_one_sorted_json_line_per_request(self):
        raw = exchange(self.sock, b'{"op":"nope"}\n')
        self.assertEqual(raw, b'{"error": "unknown op \'nope\'", "ok": false}\n')

    def test_not_json_not_an_object_no_newline(self):
        self.assertEqual(json.loads(exchange(self.sock, b"hello\n")),
                         {"ok": False, "error": "request is not JSON"})
        self.assertEqual(json.loads(exchange(self.sock, b"[1]\n")),
                         {"ok": False, "error": "request is not an object"})
        self.assertEqual(json.loads(exchange(self.sock, b'{"op":"describe"}', half_close=True)),
                         {"ok": False, "error": "request must be one JSON line under %d bytes"
                                                % 65536})
        big = b'{"op":"x","pad":"' + b"a" * 70000 + b'"}\n'
        self.assertEqual(json.loads(exchange(self.sock, big)),
                         {"ok": False, "error": "request must be one JSON line under %d bytes"
                                                % 65536})

    def test_unknown_op(self):
        for request, shown in (({"op": "zz"}, "'zz'"), ({}, "None"), ({"op": 7}, "7"),
                               ({"op": None}, "None")):
            with self.subTest(request=request):
                self.assertEqual(self.call(request),
                                 {"ok": False, "error": "unknown op %s" % shown})

    def test_the_transport_constants(self):
        # disagreement 10: nothing ties these to the client's own (nsight-run) timeouts
        self.assertEqual((server.MAX_HANDLERS, server.Handler.timeout, server.MAX_REQUEST_BYTES),
                         (64, 30, 65536))
        self.assertEqual(broker.MAX_WAIT_S, 600)
        self.assertEqual((nsight_run.POLL_S, nsight_run.substrates.BROKER_TIMEOUT_S), (60, 100))

    def test_a_connection_that_sends_nothing_is_answered_and_closed(self):
        with mock.patch.object(server.Handler, "timeout", 1):
            path = self.sock.with_name("idle.sock")
            self.serve(path)
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(s.close)
            s.settimeout(30)
            s.connect(str(path))
            line = s.makefile("rb").readline()
        self.assertEqual(json.loads(line), {
            "ok": False, "error": "no request within 1 s; the broker closed the connection"})

    def test_connections_past_the_cap_get_the_busy_line(self):
        with mock.patch.object(server, "MAX_HANDLERS", 2), \
                mock.patch.object(server.Handler, "timeout", 3):
            path = self.sock.with_name("busy.sock")
            self.serve(path)
            idle = []
            for _ in range(2):
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self.addCleanup(s.close)
                s.connect(str(path))
                idle.append(s)
            deadline = time.monotonic() + 10  # the two slots are taken once the server ran
            while True:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self.addCleanup(s.close)
                s.settimeout(10)
                s.connect(str(path))
                try:
                    s.sendall(b'{"op":"describe"}\n')
                except OSError:
                    pass  # a refused connection is closed right after the busy line, and may
                    # be gone before this send: the line is still there to read
                answer = json.loads(s.makefile("rb").readline())
                if not answer["ok"] or time.monotonic() > deadline:
                    break
        self.assertEqual(answer, {"ok": False, "error": "the broker is busy (2 connections "
                                                         "open); try again"})

    @staticmethod
    def job(**fields):
        """A submit request on the working tree, running `x`, with `fields` replacing any."""
        return dict({"op": "submit", "trees": [{}], "run": {"argv": ["x"]}}, **fields)

    def test_request_validation_is_shared(self):
        self.pinned_first()
        for bad, error in (
                ({"trees": None}, "trees must list 1 to 8 trees"),
                ({"trees": [{"x": 1}]}, "a tree is {}, "),
                ({"trees": [{"commit": "HEAD"}]}, "a commit is its full sha: 'HEAD'"),
                ({"run": {"argv": []}}, "run.argv must be a non-empty list of strings"),
                ({"run": {"argv": "ls"}}, "run.argv must be a non-empty list of strings"),
                ({"run": {"argv": [1]}}, "run.argv must be a non-empty list of strings"),
                ({"run": None}, "a job builds, runs or both"),
                ({"inputs": "a"}, "inputs must be a list of paths"),
                ({"inputs": [1]}, "inputs must be a list of paths"),
                ({"rounds": 0}, "rounds must be 1 to 50"),
                ({"time_min": "x"}, "time_min must be a positive number of minutes")):
            with self.subTest(request=bad):
                self.assertTrue(self.call(self.job(**bad))["error"].startswith(error),
                                self.call(self.job(**bad)))
        self.assertEqual(self.call({"op": "wait", "id": "j0001", "timeout_s": "x"}),
                         {"ok": False, "error": "timeout_s must be a number"})
        self.assertEqual(self.call({"op": "wait", "id": "j0001", "timeout_s": True}),
                         {"ok": False, "error": "timeout_s must be a number"})

    def test_out_validation_is_shared(self):
        self.pinned_first()
        deep = "/".join("d" * 1 for _ in range(9))
        for out in ("..", "a/../b", ".git", ".nsight/x", "/abs", "a b", "", "out\n", deep,
                    "a//b"):
            with self.subTest(out=out):
                self.assertTrue(self.call(self.job(out=out))["error"].startswith(
                    "--out must be a directory of the session"))
        self.assertTrue(job_request.OUT_RE.fullmatch("/".join("d" * 1 for _ in range(8))))
        self.assertEqual(self.call(self.job(out="-x")),
                         {"ok": False, "error": "--out must not start with '-': -x"})
        # a directory git tracks files in is refused: the results come back there
        error = self.call(self.job(out="src"))["error"]
        self.assertEqual(error, "--out src holds files git tracks (src/k.cu), and the output "
                                "directory is never sent to the job; use a directory of its "
                                "own, such as out/ or build/")
        # an `out` below a symlink is refused
        (self.clone / "elsewhere").mkdir()
        (self.clone / "lnk").symlink_to("elsewhere")
        error = self.call(self.job(out="lnk/o"))["error"]
        self.assertEqual(error, "path goes through a symlinked directory: lnk/o/x")

    def test_tree_validation_is_shared(self):
        self.pinned_first()
        self.assertEqual(self.call(self.job(trees=[{"workspace": "src"}], inputs=["a"]))[
            "error"], "inputs go with the working tree only")
        self.assertTrue(self.call(self.job(trees=[{"workspace": "nope"}]))["error"].startswith(
            "a workspace is a directory of the session"))
        (self.clone / "elsewhere").mkdir(exist_ok=True)
        (self.clone / "wslink").symlink_to("elsewhere")
        error = self.call(self.job(trees=[{"workspace": "wslink"}]))["error"]
        self.assertEqual(error, "workspace: path goes through a symlinked directory: wslink/x")
        for ws in ("..", "/abs", "a/../b"):
            error = self.call(self.job(trees=[{"workspace": ws}]))["error"]
            self.assertTrue(error.startswith("workspace: "), error)
        self.assertEqual(self.call(self.job(trees=[{"commit": "0" * 40}]))["error"],
                         "commit %s is not in the session's repository" % ("0" * 40))
        self.assertEqual(self.call(self.job(trees=[{}, {"workspace": "src"}]))["error"],
                         "the working tree or a workspace is a job's only tree; compare "
                         "commits instead")


class FakeWire(Transport, unittest.TestCase):
    """The test fake (fake_substrate.FakeBroker), over its socket: the framework's own
    behaviour: wait, the registry, the busy and stopping refusals, the job record."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.tmp = Path(d.name).resolve()
        self.clone = make_clone(self.tmp / "clone", "fake")
        self.fake = fake_substrate.FakeSubstrate(self.tmp, self.clone, pinned=False)
        self.addCleanup(self.fake.close)
        self.broker, self.sock, self.state = self.fake.broker, self.fake.sock, self.fake.state

    def serve(self, path):
        srv = server.bind(path, self.broker, "test")
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

    def call(self, request):
        return json.loads(exchange(self.sock, json.dumps(request).encode() + b"\n"))

    def n(self, value):
        return normalize(value, self.tmp)

    def pinned_first(self):
        if self.broker.pinned() is None:
            self.assertTrue(self.call({"op": "pin", "gpu": "gb10"})["ok"])

    def wait(self, job_id, timeout=30):
        r = self.call({"op": "wait", "id": job_id, "timeout_s": timeout})
        self.assertEqual(r["state"], "finished", r)
        return r["summary"]

    def test_describe_before_pin(self):
        r = self.call({"op": "describe"})
        self.assertEqual(r["kind"], "fake")
        self.assertIsNone(r["pinned"])
        self.assertEqual(sorted(r), ["environment", "gpus", "kind", "max_build_min", "max_time_min",
                                     "ok", "pinned", "session"])
        self.assertEqual((r["max_time_min"], r["max_build_min"]), (60, 60))

    def test_pin_protocol(self):
        # Every kind answers the whole pin record (nsightbrokers.substrate.Pin) and its state.
        pin = {"state": "pinned", "gpu": "gb10", "image": fake_substrate.IMAGE,
               "digest": fake_substrate.IMAGE, "reference": fake_substrate.IMAGE, "tools": None,
               "cuda_arch": fake_substrate.CUDA_ARCH, "cpu_arch": fake_substrate.CPU_ARCH}
        self.assertEqual(self.call({"op": "pin", "gpu": "gb10"}), dict(pin, ok=True, kind="fake"))
        self.assertEqual(self.call({"op": "describe"})["pinned"], pin)
        self.assertIn("pinned to gb10", self.call({"op": "pin", "gpu": "a100"})["error"])

    def test_a_preparing_pin_answers_preparing_until_it_is_done(self):
        self.broker.substrate.prepare_s = 0.3
        self.assertEqual(self.call({"op": "pin", "gpu": "gb10"})["state"], "preparing")
        self.assertEqual(self.call({"op": "describe"})["pinned"],
                         {"state": "preparing", "gpu": "gb10"})
        deadline = time.monotonic() + 30
        while self.call({"op": "pin", "gpu": "gb10"})["state"] != "pinned":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)

    def test_pin_refusals(self):
        for gpu in ("h100\n", 7, None, "a100"):
            with self.subTest(gpu=gpu):
                r = self.call({"op": "pin", "gpu": gpu})
                self.assertFalse(r["ok"])
                self.assertEqual(sorted(r), ["error", "ok"])

    def test_submit_before_pin(self):
        self.assertEqual(self.call(self.job()), {
            "ok": False, "error": "no GPU is pinned for this session yet; pin one first "
                                  "(nsight-run pin --kind fake <gpu>)"})

    def test_a_stopping_broker_refuses(self):
        self.pinned_first()
        self.broker.close()
        self.assertEqual(self.call(self.job()), {
            "ok": False, "error": "the broker is stopping"})

    def test_a_job_over_the_cost_cap_is_refused(self):
        self.broker.budget = budget.Budget(self.state, lambda: 2.0)
        self.pinned_first()
        self.broker.budget.charge(2.0)  # spend reaches the cap
        self.assertEqual(self.call(self.job()), {
            "ok": False, "code": "over_budget",
            "error": "the substrate's cost budget is reached: $2.00 of $2.00 spent. Do not run "
                     "this again unless the operator raises the budget."})
        self.assertEqual(self.broker.jobs, {})

    def test_a_tree_that_cannot_be_staged_rejects_the_job(self):
        self.pinned_first()
        summary = self.wait(self.call(self.job(inputs=["nope.cu"]))["id"])
        self.assertEqual((summary["outcome"], summary["exit_code"]), ("rejected", 76))
        self.assertEqual(summary["reason"], "the tree (working tree) could not be staged: "
                                            "input does not exist: nope.cu")

    def test_submit_wait_and_the_job_record(self):
        self.pinned_first()
        r = self.call(self.job(run={"shell": "echo hi"}))
        self.assertEqual(r, {"ok": True, "id": "j0001"})
        busy = self.call(self.job())
        self.assertEqual(busy, {"ok": False, "error":
                                "job j0001 is still in progress; wait for it first"})
        w = self.call({"op": "wait", "id": "j0001", "timeout_s": 30})
        self.assertEqual(sorted(w), ["id", "ok", "state", "submitted", "summary"])
        summary = w["summary"]
        self.assertEqual((summary["outcome"], summary["exit_code"]), ("ok", 0))
        (side,) = summary["sides"]
        self.assertEqual(side["runs"][0]["log"], "out/.nsight-job/j0001/runs/tree/r1/log")
        self.assertIn("out/.nsight-job/j0001/runs/tree/r1/rc", summary["files"])
        self.assertEqual((self.clone / side["runs"][0]["log"]).read_text(), "hi\n")
        self.assertEqual(self.call({"op": "wait", "id": "j0001", "timeout_s": 1})["state"],
                         "finished")
        record = json.loads((self.state / "jobs" / "j0001.json").read_text())
        # The handle names what the job's last phase started, so a restarted broker stops it.
        self.assertEqual(sorted(record), ["handle", "id", "request", "state", "submitted",
                                          "summary"])
        self.assertEqual(record["request"], {"trees": [{}], "inputs": [], "build": None,
                                             "argv": ["bash", "-c", "echo hi"], "rounds": 1,
                                             "out": "out", "time_min": None})
        self.assertEqual(self.call(self.job(run={"argv": ["true"]})), {"ok": True, "id": "j0002"})
        self.wait("j0002")

    def test_a_failing_job_and_a_job_that_never_starts(self):
        self.pinned_first()
        r = self.call(self.job(run={"shell": "exit 3"}))
        summary = self.wait(r["id"])
        self.assertEqual((summary["outcome"], summary["exit_code"]), ("code_failure", 3))
        self.broker.substrate.start_error = "no room"
        summary = self.wait(self.call(self.job(run={"argv": ["true"]}))["id"])
        self.assertEqual((summary["outcome"], summary["exit_code"], summary["reason"]),
                         ("infra_failure", 75, "no room"))

    def test_wait_errors_and_disk_records(self):
        self.pinned_first()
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
