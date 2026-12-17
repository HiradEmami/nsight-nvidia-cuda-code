#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for the local-job broker (host/nsight_local/broker.py, run as host/broker), its podman
commands (nsight_local.podman) and its substrate (nsight_local.substrate). The core's staging of a
job's trees is tested by tests/test_nsightbrokers_trees.py.
"""
import hashlib
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

LOCAL = Path(__file__).resolve().parent.parent
HOST = LOCAL / "host"
REPO_ROOT = LOCAL.parents[1]
sys.path.insert(0, str(REPO_ROOT / "libexec"))
sys.path.insert(0, str(HOST))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import nsightbrokers.server  # noqa: E402
import nsightbrokers.wire  # noqa: E402
from nsightbrokers import store  # noqa: E402
import nsight_jobs  # noqa: E402
import nsight_safefs  # noqa: E402
from nsightbrokers import jobspec  # noqa: E402
from nsightbrokers import trees  # noqa: E402

from nsight_local import broker  # noqa: E402
from nsight_local import substrate  # noqa: E402
from nsight_local import podman  # noqa: E402
from nsight_local import hostfacts  # noqa: E402
from nsight_local.cache import cache_key  # noqa: E402

MOUNTS = [("/var/builds/k1", "/nsight/builds/k1", "O"), ("/var/res", "/nsight/out", "rw"),
          ("/var/spec", "/nsight/spec", "ro"), ("/data/a", "/mnt/a", "ro")]
# The optional parts left out: no GPU, no memory cap, no mount.
BARE = dict(device=None, memory=None, mounts=[])


def build(**over):
    kw = dict(podman="/usr/bin/podman", name="nsight-job-1", image="localhost/env:abc",
              device="nvidia.com/gpu=all", mounts=MOUNTS, pids_limit=512, memory="64g",
              timeout_s=3600, home_kib=2048, entry="run")
    kw.update(over)
    return podman.phase_command(**kw)


def alarm_guard(test, seconds):
    """Fail `test` (not the whole run) when it takes more than `seconds`."""
    def expired(signum, frame):
        raise TimeoutError("the test took more than %d s" % seconds)
    old = signal.signal(signal.SIGALRM, expired)
    signal.alarm(seconds)
    test.addCleanup(signal.signal, signal.SIGALRM, old)
    test.addCleanup(signal.alarm, 0)


class PhaseCommandTests(unittest.TestCase):
    def test_template_is_exact(self):
        self.assertEqual(build(), [
            "/usr/bin/podman", "run", "--rm", "--name", "nsight-job-1",
            "--network=none", "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "--http-proxy=false", "--log-driver=none", "--image-volume=ignore",
            "--user", "0:0",
            "--tmpfs", "/tmp:rw,exec,nosuid,nodev,size=1g,mode=1777",
            "--tmpfs", "/var/tmp:rw,exec,nosuid,nodev,size=1g,mode=1777",
            "--tmpfs", "/run:rw,exec,nosuid,nodev,size=64m,mode=755",
            "--tmpfs", "/root:rw,exec,nosuid,nodev,size=258m,mode=700",
            "--pids-limit", "512", "--timeout", "3600", "--memory", "64g",
            "--device", "nvidia.com/gpu=all",
            "-v", "/var/builds/k1:/nsight/builds/k1:O", "-v", "/var/res:/nsight/out:rw",
            "-v", "/var/spec:/nsight/spec:ro", "-v", "/data/a:/mnt/a:ro",
            "--entrypoint", "/bin/bash", "localhost/env:abc", "/opt/nsight-runtime/run"])

    def test_optional_parts_omitted(self):
        cmd = build(**BARE)
        self.assertNotIn("--device", cmd)
        self.assertNotIn("--memory", cmd)
        self.assertNotIn("-v", cmd)

    def test_network_none_and_all_caps_dropped_always_present(self):
        for over in ({}, BARE, dict(entry="build"), dict(entry="probe")):
            cmd = build(**over)
            self.assertIn("--network=none", cmd)
            self.assertIn("--cap-drop=ALL", cmd)
            self.assertIn("--security-opt=no-new-privileges", cmd)

    def test_root_filesystem_is_writable_for_the_cdi_hooks_with_sized_tmpfs_scratch(self):
        # The GPU's CDI hooks write the root at start: --read-only fails every GPU job.
        for over in ({}, BARE):
            cmd = build(**over)
            self.assertNotIn("--read-only", cmd)
            tmpfs = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--tmpfs"]
            self.assertEqual([t.split(":")[0] for t in tmpfs], ["/tmp", "/var/tmp", "/run", "/root"])
            for spec in tmpfs:
                self.assertRegex(spec, r":rw,.*,size=\d+[mg],mode=\d+$")
                self.assertIn("nosuid", spec)
                self.assertIn("nodev", spec)

    def test_home_tmpfs_holds_the_images_root_plus_room(self):
        # podman copies the image's /root into the tmpfs (copy-up); a tmpfs smaller than it
        # fails every job at create (ENOSPC, measured), so it is sized from the image.
        def home(cmd):
            spec = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--tmpfs"][-1]
            self.assertTrue(spec.startswith("/root:"))
            self.assertNotIn("notmpcopyup", spec)
            return spec
        self.assertIn("size=256m,", home(build(home_kib=0)))
        self.assertIn("size=257m,", home(build(home_kib=1)))
        self.assertIn("size=556m,", home(build(home_kib=300 * 1024)))
        self.assertIn("size=557m,", home(build(home_kib=300 * 1024 + 1)))
        for bad in (-1, None, "12", 1.5, True):
            with self.subTest(bad), self.assertRaises(ValueError):
                build(home_kib=bad)

    def test_the_job_runs_as_container_root_whatever_the_images_user(self):
        cmd = build()
        tail = cmd.index("localhost/env:abc")
        self.assertEqual(cmd[cmd.index("--user") + 1], "0:0")
        self.assertLess(cmd.index("--user"), tail)
        self.assertNotIn("--userns", " ".join(cmd[:tail]))

    def test_home_size_command_is_locked_down_and_measures_root(self):
        cmd = podman.home_size_command(podman="/usr/bin/podman", name="nsight-local-s-home",
                                       image="localhost/env:abc")
        self.assertEqual(cmd[-5:], ["--entrypoint", "du", "localhost/env:abc", "-sxk", "/root"])
        for flag in ("--rm", "--network=none", "--cap-drop=ALL",
                     "--security-opt=no-new-privileges", "--http-proxy=false",
                     "--log-driver=none", "--read-only"):
            self.assertIn(flag, cmd)
        self.assertNotIn("--tmpfs", cmd)
        self.assertNotIn("-v", cmd)

    def test_the_cache_mounts_inside_the_tmp_tmpfs(self):
        # The cache's bind mount lands on top of the /tmp tmpfs (checked with real podman by
        # integrations/local/tests/job-isolation-test.sh); a change of its path must keep that
        # true.
        self.assertTrue(nsight_jobs.CACHE_PATH.startswith("/tmp/"))
        self.assertEqual(jobspec.CACHE, nsight_jobs.CACHE_PATH)

    def test_no_proxy_variables_and_no_stored_log(self):
        for over in ({}, BARE):
            cmd = build(**over)
            tail = cmd.index("localhost/env:abc")
            self.assertIn("--http-proxy=false", cmd[:tail])
            self.assertIn("--log-driver=none", cmd[:tail])
            self.assertNotIn("--env-host", cmd)

    def test_the_container_runs_only_the_runtimes_entry(self):
        # Nothing follows the image but the runtime's own script: the job's command reaches
        # it through the spec, never as an argument.
        for entry in ("build", "run", "probe"):
            cmd = build(entry=entry)
            self.assertEqual(cmd[cmd.index("--entrypoint"):],
                             ["--entrypoint", "/bin/bash", "localhost/env:abc",
                              "/opt/nsight-runtime/" + entry])
            self.assertEqual(jobspec.RUNTIME, "/opt/nsight-runtime")
        for bad in ("--privileged", "../run", "run x", "", None, "sh"):
            with self.subTest(bad), self.assertRaises(ValueError):
                build(entry=bad)

    def test_no_environment_variable_is_passed(self):
        # The runtime sets the job's environment from the spec; podman passes none.
        cmd = build()
        self.assertNotIn("-e", cmd)
        self.assertFalse([a for a in cmd if a.startswith(("--env", "-e="))], cmd)

    def test_no_credential_or_history_mount(self):
        cmd = build()
        mounts = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-v"]  # tmpfs are not host paths
        text = " ".join(cmd)
        for bad in ("/etc/nsight", ".claude", "history", "podman.sock", "docker.sock",
                    "/var/lib/containers", ".ssh"):
            self.assertNotIn(bad, text)
        self.assertEqual(len(mounts), len(MOUNTS))

    def test_mount_paths_must_be_absolute_without_separators(self):
        for mounts in ([("rel/ws", "/nsight/out", "rw")], [("/a:b", "/nsight/out", "rw")],
                       [("/c,d", "/tmp/.nsight-cache", "rw")], [("cache", "/c", "rw")],
                       [("/t", "/t:/x", "ro")], [("/t", "t", "ro")],
                       [("/data/a", "/mnt/a:rw", "ro")], [("/data,a", "/mnt/a", "ro")],
                       [("data", "/mnt/a", "ro")], [("/data/a", "mnt", "ro")]):
            with self.subTest(mounts), self.assertRaises(ValueError):
                build(mounts=mounts)

    def test_a_mounts_mode_is_ro_rw_or_an_overlay(self):
        for mode in ("", "U", "o", "rw,U", "ro,z", "rshared", None):
            with self.subTest(mode), self.assertRaises(ValueError):
                build(mounts=[("/data/a", "/mnt/a", mode)])

    def test_each_mount_keeps_the_mode_it_was_given(self):
        cmd = build()
        vols = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-v"]
        self.assertEqual(vols, ["%s:%s:%s" % m for m in MOUNTS])
        self.assertIn("/data/a:/mnt/a:ro", vols)


# -- the broker: ops, state, audit, limits -------------------------------------------

from local_fakes import (  # noqa: E402,F401
    FAKE_PODMAN, FAKE_SMI, GPU_LINE, IMAGE_ID, REF, RUN_DIGEST)


def git(clone, *args):
    return subprocess.run(["git", "-C", str(clone), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def make_clone(path):
    path.mkdir()
    git(path, "init", "-q")
    (path / ".gitignore").write_text("build/\n")
    (path / "src").mkdir()
    (path / "src" / "k.cu").write_text("kernel\n")
    git(path, "add", ".")
    git(path, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "init")
    (path / "new.cu").write_text("untracked but not ignored\n")
    (path / ".nsight").mkdir()
    (path / ".nsight" / "session.yaml").write_text("schema: 1\n")
    # The clone's own copy, which the agent can rewrite: the broker never reads it.
    (path / ".nsight" / "environment.json").write_text(json.dumps(
        {"reference": "evil.io/evil/image", "tools": "k1"}))
    (path / ".nsight" / "host.json").write_text(json.dumps(
        {"mounts": [{"host": "/", "container": "/host"}]}))
    return path


def run_log(job_id, out="out", side="tree", round_=1):
    """A run's log in the clone, as the summary names it."""
    return "%s/.nsight-job/%s/runs/%s/r%d/log" % (out, job_id, side, round_)


class BrokerCase(unittest.TestCase):
    no_gpu = True

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.tmp = Path(d.name).resolve()
        self.clone = make_clone(self.tmp / "clone")
        self.host = self.tmp / "host"
        self.host.mkdir()
        (self.host / "secret").write_text("TOP")
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for name, text in (("podman", FAKE_PODMAN), ("nvidia-smi", FAKE_SMI)):
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        (self.bin / "gpus.txt").write_text(GPU_LINE + "\n")
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST]})
        home = self.tmp / "home"
        self.env_record = home / "sessions" / "s1" / "environment.json"
        self.env_record.parent.mkdir(parents=True)
        self.record({"reference": REF, "tools": "k1"})
        self.data = self.tmp / "data"
        self.data.mkdir()
        self.host_json = home / "sessions" / "s1" / "host.json"
        self.host_json.write_text(json.dumps(
            {"name": "s1", "mounts": [{"host": str(self.data), "container": "/data"}]}))
        self.tools_root = home / "tools"
        self.tools = self.tools_root / "k1" / podman.host_platform().split("/")[-1]
        (self.tools / "bin").mkdir(parents=True)
        self.state = self.tmp / "state"
        self.broker = self.make_broker()
        (self.bin / "calls.jsonl").unlink(missing_ok=True)
        self.sock = self.tmp / "b.sock"
        self.serve(self.broker)

    def fake(self, cfg):
        (self.bin / "fake.json").write_text(json.dumps(cfg))

    def record(self, rec):
        self.env_record.write_text(json.dumps(rec) if isinstance(rec, dict) else rec)

    def make_broker(self, session="s1", state=None, **kw):
        kw.setdefault("no_gpu", self.no_gpu)
        b = broker.local_broker(session, self.clone, state or self.state,
                               podman=str(self.bin / "podman"),
                               nvidia_smi=str(self.bin / "nvidia-smi"),
                               cdi_specs=(str(self.tmp / "cdi.json"),),
                               host_json=self.host_json, env_record=self.env_record,
                               tools_root=self.tools_root, **kw)
        b.settle()
        b.substrate.poll_s = 0.05
        self.addCleanup(b.close)
        return b

    def serve(self, b):
        server = nsightbrokers.server.bind(self.sock, b, "test")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def call(self, request):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(60)
        try:
            s.connect(str(self.sock))
            s.sendall(json.dumps(request).encode() + b"\n")
            data = b""
            while not data.endswith(b"\n"):
                chunk = s.recv(1 << 16)
                if not chunk:
                    break
                data += chunk
        finally:
            s.close()
        return json.loads(data.decode())

    def ok(self, request):
        r = self.call(request)
        self.assertTrue(r.get("ok"), r)
        return r

    def refused(self, request, *needles):
        r = self.call(request)
        self.assertFalse(r.get("ok"), r)
        for n in needles:
            self.assertIn(n, r["error"])
        return r["error"]

    def calls(self, verb=None):
        path = self.bin / "calls.jsonl"
        if not path.exists():
            return []
        calls = [json.loads(line) for line in path.read_text().splitlines()]
        return [c for c in calls if verb is None or c[:len(verb)] == verb]

    def runs(self):
        """The `podman run` calls of the runtime: probes and job phases (the pin's /root
        measure and limits probe left out)."""
        return [c for c in self.calls(["run"])
                if c[c.index("--entrypoint") + 1] not in ("du", "cat")]

    def job_runs(self):
        """The job phases' `podman run` command lines, podman itself first (probes left
        out)."""
        return [[str(self.bin / "podman")] + c for c in self.runs()
                if not c[-1].endswith("/probe")]

    def phases(self):
        """The runtime entry of each job phase's container, in order."""
        return [c[-1].rsplit("/", 1)[-1] for c in self.job_runs()]

    def phase_runs(self, entry):
        return [c for c in self.job_runs() if c[-1] == "/opt/nsight-runtime/" + entry]

    def seen(self, entry=None):
        """What the fake podman gave each runtime run (local_fakes: envs.jsonl)."""
        path = self.bin / "envs.jsonl"
        seen = [json.loads(line) for line in path.read_text().splitlines()] \
            if path.exists() else []
        return [s for s in seen if entry is None or s["entry"] == entry]

    def kept(self):
        """The session's kept builds' keys."""
        return sorted(self.broker.substrate.builds.index.load())

    def cap_to_one_build(self, key):
        """A builds cap that holds the kept build `key` and not a second like it: the next
        job's build stays under it while it is written (past it the broker stops the job), and
        keeping it evicts `key`."""
        size = self.broker.substrate.builds.index.load()[key]["bytes"]
        self.assertGreater(size, 0)
        self.broker.substrate.builds.cap = size * 3 // 2

    def building(self):
        return sorted(os.listdir(self.state / "builds" / ".building"))

    def pin(self, gpu="h100-80gb-hbm3", b=None):
        """Pin and wait until the image is prepared; the final (pinned) answer."""
        ask = (lambda r: b.handle(r)) if b else self.ok
        deadline = time.monotonic() + 30
        while True:
            r = ask({"op": "pin", "gpu": gpu})
            if r.get("state") != "preparing":
                self.assertEqual(r.get("state"), "pinned", r)
                return r
            self.assertLess(time.monotonic(), deadline, "the pin never finished preparing")
            time.sleep(0.02)

    def pin_error(self, *needles):
        """Pin, and return the error the preparation ended with."""
        deadline = time.monotonic() + 30
        while True:
            r = self.call({"op": "pin", "gpu": "h100-80gb-hbm3"})
            if not r.get("ok"):
                for n in needles:
                    self.assertIn(n, r["error"])
                return r["error"]
            self.assertEqual(r["state"], "preparing", r)
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)

    def request(self, argv=("true",), workspace=None, **kw):
        """A submit request running `argv` on the working tree (or a workspace), with the
        request's other fields in kw (`trees` among them)."""
        trees_ = [{"workspace": workspace}] if workspace else [{}]
        return dict({"op": "submit", "trees": trees_, "run": {"argv": list(argv)}}, **kw)

    def submit(self, argv, workspace=None, **kw):
        return self.ok(self.request(argv, workspace, **kw))["id"]

    def wait(self, job_id, timeout=30):
        r = self.ok({"op": "wait", "id": job_id, "timeout_s": timeout})
        self.assertEqual(r["state"], "finished", r)
        return r["summary"]

    def run_job(self, script, **kw):
        if not (self.state / "pin.json").exists():
            self.pin()
        return self.wait(self.submit(["bash", "-c", script], **kw))

    def commit(self, rel, text):
        """Commit `text` as the clone's `rel`; its full sha."""
        (self.clone / rel).write_text(text)
        git(self.clone, "add", rel)
        git(self.clone, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", rel)
        return git(self.clone, "rev-parse", "HEAD")

    def audit(self):
        path = self.state / "audit.jsonl"
        return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []

    def containers(self):
        d = self.bin / "containers"
        return sorted(os.listdir(d)) if d.exists() else []

    def stalled_walks(self, never):
        """A tree_usage whose watchdog and cache_over walks never return until `never` is
        set; the store's own measure of a kept build (bounded by its own deadline) runs."""
        real = nsight_safefs.tree_usage

        def usage(*a, **kw):
            if a[1:2] != (store.MAX_ENTRIES,):
                return never.wait() or (0, 0, None)
            return real(*a, **kw)
        return usage

    def until(self, pred, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pred():
                return True
            time.sleep(0.02)
        return False


class UnavailableTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.tmp = Path(d.name)
        self.smi = self.tmp / "nvidia-smi"
        self.smi.write_text(FAKE_SMI)
        self.smi.chmod(0o755)
        self.cdi = self.tmp / "nvidia.json"

    def test_linux_gpu_and_cdi_is_none(self):
        (self.tmp / "gpus.txt").write_text(GPU_LINE + "\n")
        self.cdi.write_text("{}")
        self.assertIsNone(hostfacts.unavailable_reason(str(self.smi), (str(self.cdi),),
                                                           system="Linux"))

    def test_not_linux(self):
        reason = hostfacts.unavailable_reason(str(self.smi), (str(self.cdi),),
                                                   system="Darwin")
        self.assertIn("Linux", reason)
        self.assertIn("Darwin", reason)
        self.assertNotIn("nsight configure local", reason)

    def test_no_gpu(self):
        (self.tmp / "gpus.txt").write_text("")
        self.cdi.write_text("{}")
        for smi in (str(self.smi), str(self.tmp / "missing-smi")):
            reason = hostfacts.unavailable_reason(smi, (str(self.cdi),), system="Linux")
            self.assertIn("nvidia-smi -L lists none", reason)
            self.assertNotIn("nsight configure local", reason)

    def test_no_cdi_spec(self):
        (self.tmp / "gpus.txt").write_text(GPU_LINE + "\n")
        reason = hostfacts.unavailable_reason(str(self.smi), (str(self.cdi),),
                                                   system="Linux")
        self.assertIn("CDI spec", reason)
        self.assertIn("nsight configure local", reason)
        self.assertIn(str(self.cdi), reason)

    def test_a_cdi_spec_for_another_driver(self):
        (self.tmp / "gpus.txt").write_text(GPU_LINE + "\n")
        (self.tmp / "driver.txt").write_text("580.142\n")
        self.cdi.write_text('{"hostPath": "/usr/lib/x86_64-linux-gnu/libcuda.so.575.57.08"}')
        reason = hostfacts.unavailable_reason(str(self.smi), (str(self.cdi),),
                                                   system="Linux")
        self.assertIn("driver 575.57.08", reason)
        self.assertIn("580.142", reason)
        self.assertIn("nsight configure local", reason)
        self.cdi.write_text('{"hostPath": "/usr/lib/x86_64-linux-gnu/libcuda.so.580.142"}')
        self.assertIsNone(hostfacts.unavailable_reason(str(self.smi), (str(self.cdi),),
                                                           system="Linux"))


    def test_a_cdi_spec_newer_than_podman_reads(self):
        (self.tmp / "gpus.txt").write_text(GPU_LINE + "\n")
        podman = self.tmp / "podman"
        podman.write_text("#!/bin/sh\necho 'podman version 4.9.3'\n")
        podman.chmod(0o755)
        self.cdi.write_text('{"cdiVersion": "0.7.0"}')
        reason = hostfacts.unavailable_reason(str(self.smi), (str(self.cdi),), system="Linux",
                                              podman=str(podman))
        self.assertIn("podman 4.9.3 reads up to 0.6.0", reason)
        self.assertIn("nsight configure local", reason)


class PingPinTests(BrokerCase):
    def test_a_rootful_podman_is_refused_at_pin(self):
        for cfg, needle in (({"rootless": "false"}, "podman is running rootful"),
                            ({"info_fails": True}, "cannot ask podman whether it runs rootless")):
            with self.subTest(cfg):
                self.fake(dict({"id": IMAGE_ID, "digests": [RUN_DIGEST]}, **cfg))
                self.refused({"op": "pin", "gpu": "h100-80gb-hbm3"}, needle)
                self.assertEqual(self.calls(["pull"]), [])
                self.assertEqual(self.calls(["run"]), [])
                self.assertFalse((self.state / "pin.json").exists())
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "rootless": "false"})
        self.refused({"op": "pin", "gpu": "h100-80gb-hbm3"},
                     "local jobs need rootless podman so container root maps to your uid, not root")

    def test_limits_podman_does_not_apply_are_refused_at_pin(self):
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "limits": ["max", "max"]})
        self.pin_error("does not apply a local job's limits", "pids.max max",
                       "--pids-limit 4096", "delegated")
        self.assertFalse((self.state / "pin.json").exists())
        self.assertEqual(self.runs(), [])  # no probe

    def test_a_podman_that_cannot_start_a_container_is_not_called_a_limits_problem(self):
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "run_fails": True})
        error = self.pin_error("podman cannot start a container", "crun: cannot start")
        self.assertNotIn("delegated", error)

    def test_limits_probe_compares_what_the_container_got(self):
        b = self.make_broker(memory="3g")
        image = "nvcr.io/x@" + RUN_DIGEST
        for limits, ok in ((None, True),  # the fake applies both
                           ([str((3 << 30) - 65536), "4096"], True),  # rounded down to a page
                           (["max", "4096"], False), ([str(3 << 30), "max"], False),
                           ([str(1 << 30), "4096"], False), (["oops"], False)):
            with self.subTest(limits):
                cfg = {"id": IMAGE_ID, "digests": [RUN_DIGEST]}
                self.fake(dict(cfg, limits=limits) if limits else cfg)
                b.substrate._limits_ok = False
                if ok:
                    b.substrate.check_limits(image)
                    self.assertTrue(b.substrate._limits_ok)
                else:
                    with self.assertRaises(nsightbrokers.wire.BadRequest) as cm:
                        b.substrate.check_limits(image)
                    self.assertIn("--memory 3g", str(cm.exception))
        run = self.calls(["run"])[-1]
        self.assertIn("--cap-drop=ALL", run)
        self.assertIn("--network=none", run)
        self.assertEqual(run[run.index("--memory") + 1], "3g")
        self.assertEqual(run[-2:], ["/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/pids.max"])

    def test_a_cpus_setting_reaches_every_job_and_the_limits_probe(self):
        b = self.make_broker(cpus=2)
        image = "nvcr.io/x@" + RUN_DIGEST
        for limits, ok in ((None, True), ([str(1 << 30), "4096", "300000", "100000"], False),
                           ([str(1 << 30), "4096", "max", "100000"], False),
                           ([str(1 << 30), "4096"], False)):
            with self.subTest(limits):
                cfg = {"id": IMAGE_ID, "digests": [RUN_DIGEST]}
                self.fake(dict(cfg, limits=limits) if limits else cfg)
                b.substrate.memory, b.substrate._limits_ok = None, False
                if ok:
                    b.substrate.check_limits(image)
                    self.assertTrue(b.substrate._limits_ok)
                else:
                    with self.assertRaises(nsightbrokers.wire.BadRequest) as cm:
                        b.substrate.check_limits(image)
                    self.assertIn("--cpus 2", str(cm.exception))
        run = self.calls(["run"])[-1]
        self.assertEqual(run[run.index("--cpus") + 1], "2")
        self.assertEqual(run[-1], "/sys/fs/cgroup/cpu.max")
        cmd = build(cpus=1.5)
        self.assertEqual(cmd[cmd.index("--cpus") + 1], "1.5")
        self.assertNotIn("--cpus", build())
        self.assertEqual(b.handle({"op": "describe"})["cpus"], 2)

    def test_the_cpus_option(self):
        self.assertIsNone(broker.cpus_option(None))
        self.assertEqual(broker.cpus_option("2"), 2)
        self.assertEqual(broker.cpus_option(0.5), 0.5)
        self.assertEqual(broker.cpus_option(10 ** 6), os.cpu_count())
        for bad in ("0", "-1", "many", True, [], 0):
            with self.assertRaises(ValueError):
                broker.cpus_option(bad)

    def test_limits_are_probed_once_and_again_by_a_restarted_broker(self):
        self.run_job("true")
        self.run_job("true")
        probes = lambda: [c for c in self.calls(["run"]) if "cat" in c]
        self.assertEqual(len(probes()), 1)
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "limits": ["max", "max"]})
        b = self.make_broker()
        with self.assertRaises(nsightbrokers.wire.BadRequest) as cm:
            b.handle(self.request())
        self.assertIn("does not apply a local job's limits", str(cm.exception))
        self.assertEqual(len(probes()), 2)

    def test_rootless_is_asked_once(self):
        self.pin()
        b = self.broker
        b.substrate.check_rootless()
        self.assertEqual(len(self.calls(["info"])), 1)

    def test_pin_sizes_the_job_home_from_the_images_root(self):
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "root_kib": 300 * 1024})
        self.pin()
        measures = [c for c in self.calls(["run"]) if c[c.index("--entrypoint") + 1] == "du"]
        self.assertEqual(len(measures), 1)
        self.assertEqual(measures[0][-3:], [RUN_DIGEST, "-sxk", "/root"])
        self.assertEqual(json.loads((self.state / "pin.json").read_text())["home_kib"], 300 * 1024)
        self.assertIn("/root:rw,exec,nosuid,nodev,size=556m,mode=700", self.runs()[0])
        self.run_job("true", build="true")
        self.assertEqual(self.phases(), ["build", "run"])
        for cmd in self.job_runs():
            self.assertIn("/root:rw,exec,nosuid,nodev,size=556m,mode=700", cmd)

    def test_an_unmeasurable_root_pins_nothing(self):
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "root_kib": "du: error"})
        self.pin_error("cannot measure /root")
        self.assertEqual(self.runs(), [])
        self.assertFalse((self.state / "pin.json").exists())

    def test_a_pin_without_home_size_is_unreadable(self):
        (self.state / "pin.json").write_text(json.dumps(
            {"gpu": "h100-80gb-hbm3", "image": RUN_DIGEST, "digest": "sha256:" + "ab" * 32}))
        self.refused(self.request(), "unreadable")

    def test_describe_ok(self):
        r = self.ok({"op": "describe"})
        self.assertEqual(r, {"ok": True, "kind": "local", "session": "s1", "gpus": ["h100-80gb-hbm3"], "environment": REF,
                             "pinned": None, "max_time_min": substrate.TIME_LIMIT_MIN,
                             "max_build_min": substrate.BUILD_LIMIT_MIN, "memory": None,
                             "cpus": None})
        self.assertEqual(self.calls(), [])  # a describe never touches podman

    def test_describe_refuses_where_local_cannot_run(self):
        b = self.make_broker(no_gpu=False)
        uname = types.SimpleNamespace(sysname="Darwin", machine=os.uname().machine)
        with mock.patch.object(os, "uname", return_value=uname):
            with self.assertRaises(nsightbrokers.wire.BadRequest) as cm:
                b.handle({"op": "describe"})
        self.assertIn("Linux", str(cm.exception))
        uname = types.SimpleNamespace(sysname="Linux", machine=os.uname().machine)
        with mock.patch.object(os, "uname", return_value=uname):
            (self.bin / "gpus.txt").write_text("")
            with self.assertRaises(nsightbrokers.wire.BadRequest) as cm:
                b.handle({"op": "describe"})
            self.assertIn("nvidia-smi -L lists none", str(cm.exception))
            (self.bin / "gpus.txt").write_text(GPU_LINE + "\n")
            with self.assertRaises(nsightbrokers.wire.BadRequest) as cm:
                b.handle({"op": "describe"})
            self.assertIn("CDI spec", str(cm.exception))
            (self.tmp / "cdi.json").write_text("{}")
            self.assertTrue(b.handle({"op": "describe"})["ok"])

    def test_missing_or_garbled_record_fails_closed(self):
        self.env_record.unlink()
        self.assertIsNone(self.ok({"op": "describe"})["environment"])
        self.refused({"op": "pin", "gpu": "h100-80gb-hbm3"}, "environment",
                     "nsight session config s1 set environment")
        for garbled in ("{not json", "[1, 2]"):
            self.record(garbled)
            self.assertIsNone(self.ok({"op": "describe"})["environment"])
            self.refused({"op": "pin", "gpu": "h100-80gb-hbm3"}, "environment")
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.state / "pin.json").exists())

    def test_record_without_a_reference_refuses_pin(self):
        self.record({"tools": "k1"})
        self.assertIsNone(self.ok({"op": "describe"})["environment"])
        self.refused({"op": "pin", "gpu": "h100-80gb-hbm3"}, "no host record of its job "
                     "environment", "nsight session config s1 set environment")
        self.assertEqual(self.calls(), [])

    def test_clone_copies_of_the_records_are_never_read(self):
        self.pin()
        self.assertNotIn("evil.io/evil/image", json.dumps(self.calls()))
        self.run_job("true")
        self.assertNotIn(":/host", " ".join(self.job_runs()[0]))  # the planted mount, -v /:/host

    def test_every_pin_pulls_probes_once_per_digest_and_freezes_the_digest(self):
        r = self.pin()
        self.assertEqual((r["gpu"], r["image"]), ("h100-80gb-hbm3", RUN_DIGEST))
        saved = json.loads((self.state / "pin.json").read_text())
        self.assertEqual(saved, {"gpu": "h100-80gb-hbm3", "image": RUN_DIGEST,
                                 "digest": "sha256:" + "ab" * 32, "home_kib": 12,
                                 "reference": REF, "tools": "k1", "cuda_arch": "90",
                                 "cpu_arch": "neoverse-v2"})
        self.assertEqual(len(self.calls(["pull"])), 1)
        self.assertEqual(self.calls(["pull"])[0][-1], REF)
        probes = self.runs()
        self.assertEqual(len(probes), 1)
        self.assertIn("--network=none", probes[0])
        self.assertEqual(probes[0][probes[0].index("--name") + 1], "nsight-local-s1-probe")
        self.assertEqual(probes[0][-2:], [RUN_DIGEST, "/opt/nsight-runtime/probe"])
        self.assertEqual(self.seen("probe")[0]["spec"], {"job": "probe", "sides": "",
                                                         "build_keys": "", "rounds": "1",
                                                         "limit_bytes": "0",
                                                         "log_bytes": "0"})
        # The next pin pulls what the reference names now; the same digest is not probed again.
        self.assertEqual(self.pin()["image"], RUN_DIGEST)
        self.assertEqual(len(self.calls(["pull"])), 2)
        self.assertEqual(len(self.runs()), 1)
        self.assertEqual(json.loads((self.state / "pin.json").read_text()), saved)
        self.assertEqual(self.ok({"op": "describe"})["pinned"]["image"], RUN_DIGEST)
        self.assertEqual(self.ok({"op": "describe"})["pinned"]["state"], "pinned")
        self.refused({"op": "pin", "gpu": "a100"}, "pinned to h100-80gb-hbm3",
                     "only the operator")
        self.assertEqual([e["event"] for e in self.audit()], ["pin", "pin"])
        self.assertTrue((self.state / "probed.json").exists())
        self.assertEqual((self.state / "probe.log").read_text(), "probed\n")

    def test_a_new_tools_bundle_on_the_same_digest_is_probed_again(self):
        self.pin()
        self.assertEqual(len(self.runs()), 1)
        (self.tools_root / "k2" / self.tools.name / "bin").mkdir(parents=True)
        self.record({"reference": REF, "tools": "k2"})
        self.assertEqual(self.pin()["tools"], "k2")
        self.assertEqual(len(self.runs()), 2)
        self.assertIn("%s/k2/" % self.tools_root, " ".join(self.runs()[1]))

    def test_the_probes_targets_go_into_the_pin_and_every_command(self):
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "cuda_arch": "100",
                   "cpu_arch": "znver4"})
        r = self.pin()
        self.assertEqual((r["cuda_arch"], r["cpu_arch"]), ("100", "znver4"))
        s = self.run_job('echo "$NSIGHT_CUDA_ARCH $NSIGHT_CPU_ARCH" > "$NSIGHT_OUT/targets"',
                         build='echo "$NSIGHT_CUDA_ARCH $NSIGHT_CPU_ARCH" > targets')
        self.assertEqual(s["outcome"], nsight_jobs.OK)
        self.assertEqual((self.clone / "out/targets").read_text(), "100 znver4\n")
        self.assertEqual((self.state / "builds" / self.kept()[0] / "targets").read_text(),
                         "100 znver4\n")

    def test_a_cpus_limit_is_the_jobs_nsight_job_cpus_rounded_down(self):
        self.broker.substrate.cpus = 2.5
        s = self.run_job('echo "$NSIGHT_JOB_CPUS" > "$NSIGHT_OUT/cpus"')
        self.assertEqual(s["outcome"], nsight_jobs.OK)
        self.assertEqual((self.clone / "out/cpus").read_text(), "2\n")
        self.assertEqual((substrate.job_cpus(None), substrate.job_cpus(0.5)), (os.cpu_count(), 1))

    def test_targets_the_probe_did_not_find_or_garbled_are_recorded_empty(self):
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "cuda_arch": None,
                   "cpu_arch": "x; rm -rf /"})
        r = self.pin()
        self.assertEqual((r["cuda_arch"], r["cpu_arch"]), ("", ""))
        saved = json.loads((self.state / "pin.json").read_text())
        self.assertEqual((saved["cuda_arch"], saved["cpu_arch"]), ("", ""))
        self.run_job("true")
        spec = self.seen("run")[0]["spec"]
        self.assertNotIn("cuda_arch", spec)
        self.assertNotIn("cpu_arch", spec)

    def test_a_changed_environment_is_pinned_again_before_the_next_job(self):
        self.pin()
        self.assertEqual(self.run_job("true")["outcome"], nsight_jobs.OK)
        new = "nvcr.io/nvidia/cuda:13.3.0-devel-ubuntu24.04"
        self.record({"reference": new, "tools": "k1"})
        self.refused(self.request(), "environment changed",
                     "nsight-run pin --kind local h100-80gb-hbm3")
        self.assertEqual(self.pin()["reference"], new)
        self.assertEqual(self.calls(["pull"])[-1][-1], new)
        self.assertEqual([e["event"] for e in self.audit() if "pin" in e["event"]],
                         ["pin", "pin"])
        self.assertEqual(self.run_job("true")["outcome"], nsight_jobs.OK)

    def test_an_image_without_digests_is_pinned_by_its_id(self):
        self.fake({"id": IMAGE_ID, "digests": [], "present": [REF]})
        r = self.pin()
        self.assertEqual(r["image"], IMAGE_ID)
        self.assertEqual(r["digest"], "sha256:" + IMAGE_ID)

    def test_pin_refuses_an_unknown_gpu(self):
        self.refused({"op": "pin", "gpu": "a100"}, "h100-80gb-hbm3")
        self.refused({"op": "pin", "gpu": "--privileged"})
        self.refused({"op": "pin"})
        self.assertEqual(self.calls(), [])

    def test_a_refused_login_says_to_log_in(self):
        self.fake({"id": IMAGE_ID, "pull_fails": True})
        self.pin_error("cannot pull", "the registry refused the login", "podman login")

    def test_an_image_with_no_build_for_this_machine_says_so_not_login(self):
        self.fake({"id": IMAGE_ID, "pull_fails": (
            "Error: choosing an image from manifest list docker://x: no image found in image "
            "index for architecture arm64, variant \"v8\", OS linux")})
        error = self.pin_error("cannot pull", "the image has no build for this machine",
                               podman.host_platform())
        self.assertNotIn("podman login", error)

    def test_image_that_will_not_pull_is_refused_and_nothing_runs(self):
        self.fake({"id": IMAGE_ID, "pull_fails": True})
        self.pin_error("cannot pull", REF)
        self.assertEqual(self.calls(["run"]), [])
        self.assertFalse((self.state / "pin.json").exists())
        self.refused(self.request(), "pin")

    def test_a_failed_probe_pins_nothing(self):
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "probe_rc": 1})
        self.pin_error("probe", "exit 1", "needs the CUDA toolkit", "probe.log")
        self.assertFalse((self.state / "pin.json").exists())
        self.assertFalse((self.state / "probed.json").exists())
        self.assertIn("probed", (self.state / "probe.log").read_text())

    def test_a_probe_container_that_does_not_start_says_what_podman_said(self):
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "probe_start_fails": True})
        error = self.pin_error("did not run", "crun: cannot start the container")
        self.assertNotIn("needs the CUDA toolkit", error)
        self.assertFalse((self.state / "pin.json").exists())

    def test_missing_tools_bundle_refuses_pin(self):
        (self.tools / "bin").rmdir()
        self.refused({"op": "pin", "gpu": "h100-80gb-hbm3"}, "tools bundle", "make build")

    def test_submit_before_pin_is_refused(self):
        self.refused(self.request(), "pin")
        self.assertEqual(self.calls(), [])

    def test_unknown_op(self):
        self.refused({"op": "nope"}, "unknown op")


class GpuDeviceTests(BrokerCase):
    no_gpu = False

    def test_tegra_settings_reach_broker_probe_and_run_but_not_build(self):
        from nsight_local import gpu
        real_which = shutil.which
        def which(name, *args, **kwargs):
            return "/usr/bin/crun" if name == "crun" else real_which(name, *args, **kwargs)
        with mock.patch.object(gpu, "is_tegra", return_value=True), \
                mock.patch.object(gpu.shutil, "which", side_effect=which):
            self.pin_on_gpu_host()
            result = self.run_job("true", build="true")
        self.assertEqual(result["outcome"], nsight_jobs.OK)
        calls = [json.loads(line) for line in
                 (self.bin / "raw-calls.jsonl").read_text().splitlines()]
        phases = {cmd[-1].rsplit("/", 1)[-1]: cmd for cmd in calls
                  if cmd[-1].startswith("/opt/nsight-runtime/")}
        self.assertEqual(set(phases), {"probe", "build", "run"})
        for entry in ("probe", "run"):
            cmd = phases[entry]
            self.assertEqual(cmd[:3], ["--runtime", "/usr/bin/crun", "run"])
            self.assertIn("keep-groups", cmd)
            self.assertIn("NSIGHT_RT_TEGRA=1", cmd)
            self.assertIn("--network=none", cmd)
            self.assertIn("--cap-drop=ALL", cmd)
        for flag in ("--runtime", "--group-add", "--env", "--device"):
            self.assertNotIn(flag, phases["build"])

    def pin_on_gpu_host(self):
        (self.tmp / "cdi.json").write_text("{}")
        uname = types.SimpleNamespace(sysname="Linux", machine=os.uname().machine)
        patch = mock.patch.object(os, "uname", return_value=uname)
        patch.start()
        self.addCleanup(patch.stop)
        self.pin()

    def test_a_gpu_host_passes_the_device(self):
        self.pin_on_gpu_host()
        probe = self.runs()[0]
        self.assertEqual(probe[probe.index("--device") + 1], "nvidia.com/gpu=all")
        self.assertEqual(self.seen("probe")[0]["spec"]["gpu"], "1")
        self.run_job("true")
        cmd = self.job_runs()[0]
        self.assertEqual(cmd[cmd.index("--device") + 1], "nvidia.com/gpu=all")

    def test_the_build_phase_gets_no_gpu_and_no_host_mounts_and_the_run_phase_both(self):
        self.pin_on_gpu_host()
        s = self.run_job("true", build="true")
        self.assertEqual(s["outcome"], nsight_jobs.OK)
        self.assertEqual(self.phases(), ["build", "run"])
        [build_cmd], [run_cmd] = self.phase_runs("build"), self.phase_runs("run")
        self.assertNotIn("--device", build_cmd)
        self.assertFalse([a for a in build_cmd if str(self.data) in a or ":/data" in a],
                         build_cmd)
        self.assertEqual(run_cmd[run_cmd.index("--device") + 1], "nvidia.com/gpu=all")
        self.assertIn("%s:/data:ro" % self.data, run_cmd)
        self.assertEqual(self.seen("build")[0]["mounts"].get("/data"), None)
        self.assertEqual(self.seen("run")[0]["mounts"]["/data"], [str(self.data), "ro"])


class JobTests(BrokerCase):
    def expected_run(self, job_id, keys, out="out", timeout_s=None):
        """The run phase's podman argv of job `job_id` over the kept builds `keys`."""
        scratch = self.state / "scratch" / job_id
        mounts = [(str(self.state / "builds" / k), "/nsight/builds/" + k, "O")
                  for k in sorted(set(keys))]
        mounts += [(str(scratch / "res" / out), "/nsight/out", "rw"),
                   (str(scratch / "spec"), "/nsight/spec", "ro"),
                   (str(jobspec.RUNTIME_DIR), "/opt/nsight-runtime", "ro"),
                   (str(self.tools), nsight_jobs.TOOLS_PATH, "ro"),
                   (str(self.state / "cache" / cache_key(RUN_DIGEST)),
                    nsight_jobs.CACHE_PATH, "rw"),
                   (str(self.data), "/data", "ro")]
        return podman.phase_command(
            podman=str(self.bin / "podman"), name="nsight-local-s1-%s" % job_id,
            image=RUN_DIGEST, device=None, mounts=mounts, pids_limit=4096, memory=None,
            timeout_s=timeout_s or substrate.TIME_LIMIT_MIN * 60, home_kib=12, entry="run")

    def spec_keys(self, seen):
        """The kept builds a run's spec names, side by side."""
        return [line.split()[1] for line in seen["spec"]["sides"].splitlines()]

    def test_the_podman_argv_is_phase_command_end_to_end(self):
        s = self.run_job('echo hi > "$NSIGHT_OUT/a.txt"')
        [key] = self.kept()
        self.assertEqual(self.job_runs(), [self.expected_run("j0001", [key])])
        cmd = self.job_runs()[0]
        self.assertEqual(cmd[cmd.index("--timeout") + 1], str(substrate.TIME_LIMIT_MIN * 60))
        self.assertLess(cmd.index("--timeout"), cmd.index(RUN_DIGEST))
        self.assertEqual(sorted(s), ["exit_code", "files", "id", "job", "out", "outcome",
                                     "sides"])
        self.assertEqual((s["outcome"], s["exit_code"], s["id"], s["out"]),
                         (nsight_jobs.OK, 0, "j0001", "out"))
        [side] = s["sides"]
        self.assertEqual(sorted(side), ["runs", "side"])
        [run] = side["runs"]
        self.assertEqual((side["side"], run["round"], run["exit_code"], run["log"], run["tail"]),
                         ("tree", 1, 0, run_log("j0001"), []))
        self.assertIsInstance(run["seconds"], float)
        self.assertIn("out/a.txt", s["files"])
        self.assertIn(run_log("j0001"), s["files"])
        self.assertEqual(s["job"]["image"], RUN_DIGEST)
        self.assertEqual((self.clone / "out/a.txt").read_text(), "hi\n")
        self.assertTrue((self.clone / run["log"]).exists())
        # The tree the job got: .gitignore, new.cu and src/k.cu; never .nsight or .git.
        self.assertEqual(sorted(trees.iter_files(self.state / "builds" / key)),
                         [".gitignore", "new.cu", "src/k.cu"])
        spec = self.seen("run")[0]["spec"]
        self.assertEqual(spec["argv"], "bash\0-c\0echo hi > \"$NSIGHT_OUT/a.txt\"\0")
        self.assertEqual(spec["sides"], "tree %s\n" % key)

    def test_flag_shaped_agent_values_reach_only_the_spec(self):
        self.pin()
        flags = ["--privileged", "-v", "/:/h", "--device=/dev/mem"]
        bad = ("--privileged", "/:/h", "/dev/mem", "--device=x")

        def check(job_id, argv, out):
            cmd = self.job_runs()[-1]
            seen = self.seen("run")[-1]
            self.assertEqual(cmd, self.expected_run(job_id, self.spec_keys(seen), out))
            head = cmd[:cmd.index(RUN_DIGEST)]
            for i, a in enumerate(head):
                if any(f in a for f in bad):
                    # only as part of a path the broker made, inside a -v value
                    self.assertEqual(head[i - 1], "-v", a)
                    self.assertTrue(a.startswith(str(self.state / "scratch" / job_id) + "/"), a)
            self.assertEqual(cmd[cmd.index(RUN_DIGEST) + 1:], ["/opt/nsight-runtime/run"])
            self.assertEqual(seen["spec"]["argv"], "".join(a + "\0" for a in argv))

        s = self.wait(self.submit(flags, out="o--privileged"))
        self.assertEqual(s["id"], "j0001")
        check("j0001", flags, "o--privileged")
        # The flags were the job's command, run by the runtime as given.
        self.assertEqual(s["sides"][0]["runs"][0]["exit_code"], 127)
        self.assertIn("--privileged", " ".join(s["sides"][0]["runs"][0]["tail"]))
        (self.clone / "-v").mkdir()
        (self.clone / "-v" / "f").write_text("x")
        self.wait(self.submit(["true"], workspace="-v", out="o"))
        check("j0002", ["true"], "o")
        (self.clone / "--device=x").write_text("x")
        self.wait(self.submit(["true"], inputs=["--device=x"]))
        check("j0003", ["true"], "out")
        for out in ("--privileged", "-o", "-p/x"):
            self.refused(self.request(out=out), "must not start with")

    def test_exit_codes_map_to_outcomes(self):
        s = self.run_job("exit 3")
        self.assertEqual((s["outcome"], s["exit_code"]), (nsight_jobs.CODE_FAILURE, 3))
        self.assertEqual(s["failed"], {"side": "tree", "phase": "run", "round": 1})
        self.assertEqual(s["sides"][0]["runs"][0]["exit_code"], 3)
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "run_fails": True})
        s = self.run_job("true")
        self.assertEqual((s["outcome"], s["exit_code"]), (nsight_jobs.INFRA_FAILURE,
                                                          nsight_jobs.EXIT_INFRA))
        self.assertIn("run phase", s["reason"])
        self.assertIn("cannot start the container", s["reason"])

    def test_only_out_comes_back_and_internals_are_never_staged(self):
        (self.clone / ".git" / "marker").write_text("git")
        s = self.run_job('find . > "$NSIGHT_OUT/listing" && echo junk > stray '
                         '&& echo changed > src/k.cu')
        listing = (self.clone / "out/listing").read_text().split()
        self.assertIn("./src/k.cu", listing)
        for bad in ("./.git", "./.nsight", "./.nsight/session.yaml"):
            self.assertNotIn(bad, listing)
        self.assertFalse((self.clone / "stray").exists())
        self.assertEqual((self.clone / "src/k.cu").read_text(), "kernel\n")
        self.assertTrue(all(f.startswith("out/") for f in s["files"]), s["files"])

    def test_a_workspace_job_runs_in_the_workspace_and_returns_under_out(self):
        (self.clone / "w").mkdir()
        (self.clone / "w" / "in.txt").write_text("IN")
        s = self.run_job('cp in.txt "$NSIGHT_OUT/copy"', workspace="w", out="o")
        self.assertEqual(s["outcome"], nsight_jobs.OK)
        self.assertEqual((self.clone / "o/copy").read_text(), "IN")
        self.assertEqual(s["sides"][0]["runs"][0]["log"], run_log("j0001", "o"))
        self.assertIn("o/copy", s["files"])
        self.assertEqual(sorted(trees.iter_files(self.state / "builds" / self.kept()[0])),
                         ["in.txt"])

    def test_planted_symlinks_never_reach_outside(self):
        # A symlinked dir under out in the clone; a job-planted symlink under out; a
        # job-planted symlink for its own exit code.
        (self.clone / "out").mkdir()
        os.symlink(self.host, self.clone / "out" / "sub")
        s = self.run_job('mkdir -p "$NSIGHT_OUT/sub" && echo JOB > "$NSIGHT_OUT/sub/secret"')
        self.assertEqual((self.host / "secret").read_text(), "TOP")
        self.assertEqual(s["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("symlink", s["reason"])
        os.unlink(self.clone / "out" / "sub")
        s = self.run_job('ln -s %s "$NSIGHT_OUT/link" && echo x > "$NSIGHT_OUT/f"' % self.host)
        self.assertTrue((self.clone / "out/link").is_symlink())
        self.assertEqual(sorted(os.listdir(self.host)), ["secret"])
        # The runtime writes the exit code through the link (inside out): read with
        # O_NOFOLLOW, it is no exit code at all.
        s = self.run_job('echo 0 > "$NSIGHT_OUT/zero"; '
                         'ln -s ../../../../../zero "$NSIGHT_OUT/.nsight-job/j0003/runs/tree/r1/rc"')
        self.assertIsNone(s["sides"][0]["runs"][0]["exit_code"])
        self.assertEqual((s["outcome"], s["exit_code"]), (nsight_jobs.CODE_FAILURE, 1))

    def test_symlinked_workspace_out_and_input_are_refused(self):
        self.pin()
        os.symlink(self.host, self.clone / "w")
        self.refused(self.request(workspace="w"), "symlink")
        os.symlink(self.host, self.clone / "o")
        self.refused(self.request(out="o/x"), "symlink")
        os.symlink(self.host, self.clone / "d")
        for inputs in (["d/secret"], ["../host/secret"]):
            s = self.wait(self.submit(["true"], inputs=inputs))
            self.assertEqual((s["outcome"], s["exit_code"]),
                             (nsight_jobs.REJECTED, nsight_jobs.EXIT_REJECTED), s)
        self.assertEqual(self.job_runs(), [])
        self.assertEqual(self.kept(), [])

    def test_symlinked_dot_nsight_is_never_touched(self):
        shutil.rmtree(self.clone / ".nsight")
        os.symlink(self.host, self.clone / ".nsight")
        s = self.run_job('echo ok > "$NSIGHT_OUT/a"')
        self.assertEqual(s["outcome"], nsight_jobs.OK)
        self.assertEqual(sorted(os.listdir(self.host)), ["secret"])

    def test_one_job_at_a_time(self):
        self.pin()
        first = self.submit(["sleep", "30"])
        self.refused(self.request(), "still in progress", first)
        self.broker.close()
        self.assertEqual(self.wait(first)["outcome"], nsight_jobs.INFRA_FAILURE)

    def test_time_limit_kills_and_removes_the_container(self):
        self.pin()
        self.broker.substrate.time_limit_s = 1
        # The job would sleep 300 s: its outcome is the time limit's.
        s = self.wait(self.submit(["sleep", "300"]), timeout=50)
        self.assertEqual(s["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("time limit", s["reason"])
        self.assertIn(["rm", "-f", "-t", "0", "nsight-local-s1-j0001"], self.calls(["rm"]))
        # no stop timeout: the runtime (PID 1) ignores SIGTERM, so a grace period would let
        # the job run on
        for call in self.calls(["rm"]):
            self.assertEqual(call[:4], ["rm", "-f", "-t", "0"], call)
        self.assertEqual(self.containers(), [])
        self.assertFalse((self.state / "scratch" / "j0001").exists())
        self.assertIn(run_log("j0001"), s["files"])
        self.assertTrue((self.clone / run_log("j0001")).exists())
        # The broker keeps serving.
        self.assertEqual(self.run_job("true")["outcome"], nsight_jobs.OK)

    def test_a_requests_time_min_shortens_the_run_limit_never_lengthens_it(self):
        self.pin()
        for time_min, timeout in ((1, "60"), (substrate.TIME_LIMIT_MIN + 30,
                                              str(substrate.TIME_LIMIT_MIN * 60))):
            self.wait(self.submit(["true"], time_min=time_min))
            cmd = self.job_runs()[-1]
            self.assertEqual(cmd[cmd.index("--timeout") + 1], timeout)

    def test_scratch_growth_past_the_cap_kills_the_job(self):
        self.broker.substrate.scratch_cap = 100_000
        s = self.run_job('head -c 1000000 /dev/zero > "$NSIGHT_OUT/big"; sleep 30')
        self.assertEqual(s["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("100000 bytes", s["reason"])
        self.assertIn("its results", s["reason"])
        self.assertEqual(self.containers(), [])
        self.assertFalse((self.state / "scratch" / "j0001").exists())

    def test_a_stopped_job_keeps_its_reason_and_gets_back_only_its_record(self):
        # Its output is past the copy-back cap too: that must not replace the breach.
        self.broker.substrate.scratch_cap, self.broker.substrate.max_out = 100_000, 50_000
        s = self.run_job('head -c 1000000 /dev/zero > "$NSIGHT_OUT/big"; sleep 30')
        self.assertEqual(s["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("100000 bytes", s["reason"])
        self.assertTrue(s["reason"].endswith("it was stopped"), s["reason"])
        self.assertFalse((self.clone / "out" / "big").exists())
        self.assertIn(run_log("j0001"), s["files"])
        self.assertTrue(all(f.startswith("out/.nsight-job/j0001/") for f in s["files"]),
                        s["files"])

    def test_close_removes_a_running_container(self):
        self.pin()
        job_id = self.submit(["sleep", "30"])
        self.assertTrue(self.until(lambda: self.containers() == ["nsight-local-s1-j0001"]))
        self.broker.close()
        self.assertEqual(self.containers(), [])
        self.assertIn("nsight-local-s1-j0001", [c[-1] for c in self.calls(["rm"])])
        s = self.wait(job_id)
        self.assertEqual(s["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("broker stopped", s["reason"])

    def test_wait_after_restart_returns_the_saved_summary(self):
        s = self.run_job("exit 4")
        b = self.make_broker()
        self.assertEqual(b.handle({"op": "wait", "id": "j0001"})["summary"], s)
        self.assertEqual(b.handle(self.request())["id"], "j0002")
        with self.assertRaises(nsightbrokers.wire.BadRequest):
            b.handle({"op": "wait", "id": "../pin"})

    def test_a_job_left_by_a_dead_broker_is_finished_with_failure(self):
        self.pin()
        jobs = self.state / "jobs"
        (jobs / "j0007.json").write_text(json.dumps(
            {"id": "j0007", "state": "running", "submitted": time.time(),
             "handle": "nsight-local-s1-j0007", "request": {"trees": [{}], "inputs": [], "build": None, "argv": ["sleep", "30"],
                         "rounds": 1, "out": "out", "time_min": None}}))
        b = self.make_broker()
        r = b.handle({"op": "wait", "id": "j0007", "timeout_s": 5})
        self.assertEqual(r["state"], "finished")
        self.assertEqual(r["summary"]["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("broker", r["summary"]["reason"])
        self.assertIn("nsight-local-s1-j0007", [c[-1] for c in self.calls(["rm"])])
        self.assertEqual(b.handle(self.request())["id"], "j0008")

    def test_a_restarted_broker_removes_the_trees_of_a_job_a_dead_one_left_unfinished(self):
        self.run_job("true", build="true")
        [key] = self.kept()
        (self.state / "jobs" / "j0002.json").write_text(json.dumps(
            {"id": "j0002", "state": "running", "submitted": time.time(),
             "request": {"trees": [{}], "inputs": [], "build": None, "argv": ["true"],
                         "rounds": 1, "out": "out", "time_min": None}}))
        left = self.state / "builds" / ".building" / "j0002-0"
        (left / "d").mkdir(parents=True)
        (left / "d" / "f").write_text("x")
        os.chmod(left / "d", 0)
        self.make_broker()
        self.assertEqual(self.building(), [])
        self.assertEqual(self.kept(), [key])

    def test_starting_sweeps_nothing_no_record_names(self):
        """What a hard kill leaves that no job record names stays in the session's state, which
        goes with the session; no start looks for it."""
        stray = self.state / "builds" / ".building" / "j0005-0"
        stray.mkdir(parents=True)
        scratch = self.state / "scratch" / "j0005"
        scratch.mkdir(parents=True)
        (self.bin / "calls.jsonl").unlink(missing_ok=True)
        self.make_broker()
        self.assertTrue(stray.is_dir() and scratch.is_dir())
        self.assertEqual(self.calls(["rm"]), [])

    def test_two_sessions_do_not_collide(self):
        self.pin()
        other = self.make_broker(session="s2", state=self.tmp / "state2")
        self.pin(b=other)
        a = self.submit(["true"])
        b = other.handle(self.request())["id"]
        self.assertEqual(a, b)
        self.wait(a)
        other.handle({"op": "wait", "id": b, "timeout_s": 30})
        names = sorted(c[c.index("--name") + 1] for c in self.job_runs())
        self.assertEqual(names, ["nsight-local-s1-j0001", "nsight-local-s2-j0001"])
        with self.assertRaises(ValueError):
            self.make_broker(session="bad/name")

    def test_audit_is_host_side(self):
        s = self.run_job("true")
        events = [e["event"] for e in self.audit()]
        self.assertEqual(events, ["pin", "submit", "start", "finish"])
        submit = self.audit()[1]
        self.assertEqual(submit["request"]["argv"], ["bash", "-c", "true"])
        start = self.audit()[2]
        self.assertEqual((start["container"], start["phase"]), ("nsight-local-s1-j0001", "run"))
        self.assertEqual(start["argv_sha256"], hashlib.sha256(
            json.dumps(self.job_runs()[0]).encode()).hexdigest())
        self.assertEqual(self.audit()[3]["outcome"], s["outcome"])
        found = subprocess.run(["grep", "-rl", '"event"', str(self.clone)],
                               capture_output=True, text=True).stdout
        self.assertEqual(found, "")

    @unittest.skipIf(shutil.which("ccache"), "the runtime writes ccache's own counters")
    def test_the_build_cache_is_broker_owned_and_its_counters_are_never_followed(self):
        s = self.run_job('printf "direct_cache_hit\\t2\\ncache_miss\\t1\\n" '
                         '> "$NSIGHT_OUT/.nsight-job/j0001/ccache-stats-run"')
        cache = self.state / "cache" / cache_key(RUN_DIGEST)
        self.assertTrue(cache.is_dir())
        self.assertFalse((self.clone / ".nsight" / "cache").exists())
        self.assertEqual(s["build_cache"], {"hits": 2, "misses": 1, "uncacheable": 0})
        self.assertEqual(s["outcome"], nsight_jobs.OK)
        # A job-planted symlink in the record is never followed.
        (self.host / "stats").write_text("direct_cache_hit\t9\n")
        s = self.run_job('ln -s %s/stats "$NSIGHT_OUT/.nsight-job/j0002/ccache-stats-run"'
                         % self.host)
        self.assertNotIn("build_cache", s)

    def test_scratch_is_removed_and_log_kept(self):
        self.run_job("true")
        self.assertEqual(os.listdir(self.state / "scratch"), [])
        self.assertTrue((self.state / "jobs" / "j0001.log").exists())
        self.assertTrue((self.state / "jobs" / "j0001.json").exists())


class BuildTests(BrokerCase):
    """The build phase, kept builds and the sides of a job."""

    def test_a_second_job_on_an_unchanged_tree_reuses_its_kept_build(self):
        script = 'cat product > "$NSIGHT_OUT/p"'
        s = self.run_job(script, build="echo built > product")
        self.assertEqual(s["outcome"], nsight_jobs.OK)
        [key] = self.kept()
        build = s["sides"][0]["build"]
        self.assertEqual(build["state"], "built")
        self.assertEqual(build["log"], "out/.nsight-job/j0001/build/%s/log" % key)
        self.assertIsInstance(build["seconds"], float)
        self.assertTrue((self.clone / build["log"]).exists())
        self.assertEqual((self.clone / "out/p").read_text(), "built\n")
        self.assertEqual(self.phases(), ["build", "run"])
        s = self.run_job(script, build="echo built > product")
        self.assertEqual(s["outcome"], nsight_jobs.OK)
        self.assertEqual(s["sides"][0]["build"], {"state": "kept"})
        self.assertEqual(self.phases(), ["build", "run", "run"])
        self.assertEqual(self.kept(), [key])
        self.assertEqual((self.clone / "out/p").read_text(), "built\n")

    def test_an_edited_tree_builds_again(self):
        self.run_job("true", build="echo built > product")
        [first] = self.kept()
        (self.clone / "src" / "k.cu").write_text("kernel 2\n")
        s = self.run_job("true", build="echo built > product")
        self.assertEqual(s["sides"][0]["build"]["state"], "built")
        self.assertEqual(self.phases(), ["build", "run", "build", "run"])
        self.assertEqual(len(self.kept()), 2)
        self.assertIn(first, self.kept())
        # So does the same tree with another build command.
        s = self.run_job("true", build="echo other > product")
        self.assertEqual(s["sides"][0]["build"]["state"], "built")
        self.assertEqual(len(self.kept()), 3)

    def test_a_failed_build_fails_the_job_and_runs_nothing(self):
        s = self.run_job('echo ran > "$NSIGHT_OUT/ran"', build="echo broken; exit 2")
        self.assertEqual((s["outcome"], s["exit_code"]), (nsight_jobs.CODE_FAILURE, 2))
        self.assertEqual(s["failed"], {"side": "tree", "phase": "build"})
        [side] = s["sides"]
        self.assertNotIn("runs", side)
        self.assertEqual((side["build"]["state"], side["build"]["exit_code"]), ("failed", 2))
        self.assertIn("broken", side["build"]["tail"])
        self.assertIn("broken", (self.clone / side["build"]["log"]).read_text())
        self.assertEqual(self.phases(), ["build"])
        self.assertFalse((self.clone / "out/ran").exists())
        self.assertEqual(self.kept(), [])
        self.assertEqual(self.building(), [])
        # The next job builds it again.
        s = self.run_job("true", build="echo broken; exit 2")
        self.assertEqual(s["sides"][0]["build"]["state"], "failed")
        self.assertEqual(self.phases(), ["build", "build"])

    def test_one_failed_build_of_two_sides_fails_the_job_and_keeps_the_other(self):
        a = self.commit("src/k.cu", "kernel a\n")
        b = self.commit("src/k.cu", "kernel b\n")
        s = self.run_job("true", trees=[{"commit": a}, {"commit": b}],
                         build="grep -q 'kernel a' src/k.cu")
        self.assertEqual(s["failed"], {"side": b[:12], "phase": "build"})
        self.assertEqual([x["build"]["state"] for x in s["sides"]], ["built", "failed"])
        self.assertEqual(self.phases(), ["build"])
        self.assertEqual(len(self.kept()), 1)
        self.assertEqual(self.building(), [])

    def test_the_build_phase_stages_each_tree_and_mounts_it_writable_at_its_key(self):
        s = self.run_job("true", build="echo built > product")
        [key] = self.kept()
        [build_cmd] = self.phase_runs("build")
        building = self.state / "builds" / ".building" / "j0001-0"
        self.assertIn("%s:/nsight/builds/%s:rw" % (building, key), build_cmd)
        self.assertEqual(build_cmd[build_cmd.index("--timeout") + 1],
                         str(substrate.BUILD_LIMIT_MIN * 60))
        spec = self.seen("build")[0]["spec"]
        self.assertEqual((spec["build"], spec["build_keys"]), ("echo built > product",
                                                               key + "\n"))
        self.assertNotIn("argv", spec)
        self.assertEqual(s["outcome"], nsight_jobs.OK)

    def test_the_run_mounts_each_kept_build_as_an_overlay_and_leaves_it_as_it_was(self):
        s = self.run_job('echo changed > product; echo stray > extra; rm src/k.cu; '
                         'cat product > "$NSIGHT_OUT/p"', build="echo built > product")
        self.assertEqual(s["outcome"], nsight_jobs.OK)
        self.assertEqual((self.clone / "out/p").read_text(), "changed\n")
        [key] = self.kept()
        kept = self.state / "builds" / key
        [run_cmd] = self.phase_runs("run")
        self.assertIn("%s:/nsight/builds/%s:O" % (kept, key), run_cmd)
        self.assertEqual((kept / "product").read_text(), "built\n")
        self.assertFalse((kept / "extra").exists())
        self.assertEqual((kept / "src" / "k.cu").read_text(), "kernel\n")
        # The next job sees the kept build, not what the last one wrote.
        s = self.run_job('cat product > "$NSIGHT_OUT/p"; test -e src/k.cu',
                         build="echo built > product")
        self.assertEqual(s["outcome"], nsight_jobs.OK)
        self.assertEqual((self.clone / "out/p").read_text(), "built\n")

    def test_two_commits_side_by_side_are_two_sides(self):
        a = self.commit("src/k.cu", "kernel a\n")
        b = self.commit("src/k.cu", "kernel b\n")
        s = self.run_job('cat src/k.cu product > "$NSIGHT_OUT/k"',
                         trees=[{"commit": a}, {"commit": b}], build="echo built > product")
        self.assertEqual(s["outcome"], nsight_jobs.OK)
        self.assertEqual([(x["side"], x["commit"]) for x in s["sides"]],
                         [(a[:12], a), (b[:12], b)])
        self.assertEqual([x["build"]["state"] for x in s["sides"]], ["built", "built"])
        self.assertEqual([[r["round"] for r in x["runs"]] for x in s["sides"]], [[1], [1]])
        self.assertEqual((self.clone / "out" / a[:12] / "r1" / "k").read_text(),
                         "kernel a\nbuilt\n")
        self.assertEqual((self.clone / "out" / b[:12] / "r1" / "k").read_text(),
                         "kernel b\nbuilt\n")
        self.assertEqual(s["sides"][1]["runs"][0]["log"], run_log("j0001", side=b[:12]))
        self.assertEqual(self.phases(), ["build", "run"])
        self.assertEqual(len(self.kept()), 2)
        [run_cmd] = self.phase_runs("run")
        self.assertEqual(sum(1 for a_ in run_cmd if a_.endswith(":O")), 2)
        # A commit holds only what git does: never the untracked new.cu.
        for key in self.kept():
            self.assertEqual(sorted(trees.iter_files(self.state / "builds" / key)),
                             [".gitignore", "product", "src/k.cu"])

    def test_the_same_commit_twice_is_two_sides_and_rounds_run_each_side_every_round(self):
        head = git(self.clone, "rev-parse", "HEAD")
        s = self.run_job('echo "$NSIGHT_OUT" > "$NSIGHT_OUT/where"',
                         trees=[{"commit": head}, {"commit": head}], rounds=3)
        self.assertEqual(s["outcome"], nsight_jobs.OK)
        names = [head[:12], head[:12] + "#2"]
        self.assertEqual([x["side"] for x in s["sides"]], names)
        self.assertEqual([[r["round"] for r in x["runs"]] for x in s["sides"]],
                         [[1, 2, 3], [1, 2, 3]])
        for name in names:
            for r in (1, 2, 3):
                self.assertIn("out/%s/r%d/where" % (name, r), s["files"])
                self.assertIn(run_log("j0001", side=name, round_=r), s["files"])
        [key] = self.kept()
        self.assertEqual(self.seen("run")[0]["spec"]["sides"],
                         "%s %s\n%s %s\n" % (names[0], key, names[1], key))
        self.assertEqual(self.seen("run")[0]["spec"]["rounds"], "3")
        [run_cmd] = self.phase_runs("run")
        self.assertEqual(sum(1 for a in run_cmd if a.endswith(":O")), 1)

    def test_a_session_without_a_build_command_runs_no_build_phase(self):
        s = self.run_job('echo ran > "$NSIGHT_OUT/ran"')
        self.assertEqual(s["outcome"], nsight_jobs.OK)
        self.assertNotIn("build", s["sides"][0])
        self.assertEqual(self.phases(), ["run"])
        s = self.run_job("true")
        self.assertNotIn("build", s["sides"][0])
        self.assertEqual(self.phases(), ["run", "run"])

    def test_a_build_alone_runs_no_run_phase(self):
        self.pin()
        s = self.wait(self.ok({"op": "submit", "trees": [{}], "build": "echo built > product",
                               "run": None})["id"])
        self.assertEqual(s["outcome"], nsight_jobs.OK)
        self.assertEqual(self.phases(), ["build"])
        self.assertEqual(s["sides"][0]["build"]["state"], "built")
        self.assertNotIn("runs", s["sides"][0])
        self.assertEqual(len(self.kept()), 1)

    def test_the_least_recently_used_kept_build_is_evicted_past_the_cap(self):
        self.run_job("true", build="echo built > product")
        [first] = self.kept()
        self.cap_to_one_build(first)
        self.assertEqual([e for e in self.audit() if e["event"] == "evict"], [])
        (self.clone / "src" / "k.cu").write_text("kernel 2\n")
        self.run_job("true", build="echo built > product")
        [second] = self.kept()
        self.assertNotEqual(first, second)
        self.assertFalse((self.state / "builds" / first).exists())
        evicted = [(e["id"], e["evicted"]) for e in self.audit() if e["event"] == "evict"]
        self.assertEqual(evicted, [("j0002", [first])])

    def test_a_build_writing_past_the_builds_cap_is_stopped(self):
        self.broker.substrate.builds.cap = 100_000
        s = self.run_job("true", build="head -c 1000000 /dev/zero > big; sleep 30")
        self.assertEqual(s["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("its builds", s["reason"])
        self.assertIn("100000 bytes", s["reason"])
        self.assertEqual(self.phases(), ["build"])
        self.assertEqual(self.containers(), [])
        self.assertEqual(self.kept(), [])
        self.assertEqual(self.building(), [])
        self.assertFalse((self.state / "scratch" / "j0001").exists())

    def test_the_build_phase_has_its_own_time_limit(self):
        self.pin()
        self.broker.substrate.build_limit_s = 1
        s = self.wait(self.ok({"op": "submit", "trees": [{}], "build": "sleep 300",
                               "run": {"argv": ["true"]}})["id"], timeout=50)
        self.assertEqual(s["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("time limit", s["reason"])
        self.assertEqual(self.phases(), ["build"])
        self.assertEqual(self.kept(), [])
        self.assertEqual(self.containers(), [])

    def test_a_tree_that_cannot_be_staged_is_rejected_and_nothing_runs(self):
        self.pin()
        self.broker.substrate.max_in = 10
        s = self.wait(self.submit(["true"], build="true"))
        self.assertEqual((s["outcome"], s["exit_code"]),
                         (nsight_jobs.REJECTED, nsight_jobs.EXIT_REJECTED))
        self.assertIn("could not be staged", s["reason"])
        self.assertEqual(self.job_runs(), [])
        self.assertEqual(self.kept(), [])

    def test_a_rejected_tree_leaves_nothing_staged(self):
        self.pin()
        (self.clone / "big").write_text("x" * 100)
        self.broker.substrate.max_in = 50
        s = self.wait(self.submit(["true"]))
        self.assertEqual(s["outcome"], nsight_jobs.REJECTED)
        self.assertEqual(self.building(), [])


class CleanupAndBoundsTests(BrokerCase):
    """Cleanup, bounds, async pin, container removal."""

    # A job's results with mode-000 directories cannot wedge the broker.
    def test_a_job_making_a_000_directory_cannot_wedge_the_broker(self):
        self.run_job('cd "$NSIGHT_OUT" && mkdir -p d/e && touch d/e/f && chmod 000 d')
        self.assertEqual(os.listdir(self.state / "scratch"), [])
        self.assertEqual(self.run_job("true")["outcome"], nsight_jobs.OK)

    def test_nested_modes_and_a_planted_host_symlink_in_scratch(self):
        os.chmod(self.host, 0o700)
        self.run_job('cd "$NSIGHT_OUT" && mkdir -p a/b/c && touch a/b/c/f && ln -s %s a/ln && '
                     'chmod 000 a/b/c && chmod 500 a/b && chmod 000 a' % self.host)
        self.assertEqual(os.listdir(self.state / "scratch"), [])
        self.assertEqual((self.host / "secret").read_text(), "TOP")
        self.assertEqual(stat.S_IMODE(os.stat(self.host).st_mode), 0o700)
        self.assertEqual(self.run_job("true")["outcome"], nsight_jobs.OK)

    def test_a_build_making_a_000_directory_cannot_wedge_the_broker(self):
        self.pin()
        s = self.wait(self.ok({"op": "submit", "trees": [{}], "run": None,
                               "build": "mkdir -p d/e && touch d/e/f && chmod 000 d"})["id"])
        self.assertEqual(s["outcome"], nsight_jobs.OK, s)
        [first] = self.kept()
        self.cap_to_one_build(first)  # the next job's build evicts this one
        (self.clone / "src" / "k.cu").write_text("kernel 2\n")
        s = self.wait(self.ok({"op": "submit", "trees": [{}], "run": None,
                               "build": "true"})["id"])
        self.assertEqual(s["outcome"], nsight_jobs.OK, s)
        self.assertNotIn(first, self.kept())
        self.assertFalse(os.path.lexists(self.state / "builds" / first))

    def test_reap_stale_with_a_000_tree_and_the_constructor_survives(self):
        self.pin()
        d = self.state / "scratch" / "j0009" / "res" / "d"
        d.mkdir(parents=True)
        (d / "f").write_text("x")
        os.chmod(d, 0)
        (self.state / "jobs" / "j0009.json").write_text(json.dumps(
            {"id": "j0009", "state": "running",
             "request": {"trees": [{}], "inputs": [], "build": None, "argv": ["true"],
                         "rounds": 1, "out": "out", "time_min": None}}))
        b = self.make_broker()
        self.assertFalse(os.path.lexists(self.state / "scratch" / "j0009"))
        self.assertEqual(b.handle({"op": "wait", "id": "j0009"})["summary"]["outcome"],
                         nsight_jobs.INFRA_FAILURE)
        job = b.handle(self.request())["id"]
        self.assertEqual(b.handle({"op": "wait", "id": job, "timeout_s": 30})["state"],
                         "finished")

    def test_the_job_always_finishes_even_when_recording_fails(self):
        self.pin()
        real = self.broker.audit

        def audit(event):
            if event.get("event") == "finish":
                raise OSError("disk full")
            real(event)
        self.broker.audit = audit
        r = self.ok({"op": "wait", "id": self.submit(["true"]), "timeout_s": 30})
        self.assertEqual(r["state"], "finished")
        self.broker.audit = real
        self.assertEqual(self.run_job("true")["outcome"], nsight_jobs.OK)

    # The build cache is bounded.
    def test_cache_growth_past_its_cap_kills_the_job(self):
        self.broker.substrate.cache.cap = 100_000
        s = self.run_job('head -c 1000000 /dev/zero > "$NSIGHT_RT_CACHE/big"; sleep 30')
        self.assertEqual(s["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("build cache", s["reason"])
        self.assertEqual(self.containers(), [])

    def test_cache_growth_in_the_build_phase_kills_the_job(self):
        self.broker.substrate.cache.cap = 100_000
        s = self.run_job("true", build='head -c 1000000 /dev/zero > "$NSIGHT_RT_CACHE/big"; '
                                      'sleep 30')
        self.assertEqual(s["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("the build cache grew past its cap and was reset", s["reason"])
        self.assertEqual(self.phases(), ["build"])
        self.assertEqual(self.kept(), [])

    # Empty files and entry counts are bounded; a stalled poll does not stop the clock.
    def test_many_empty_files_are_killed(self):
        # 3000 empty files hold no data; at 4096 bytes an inode they are 12 MB of disk.
        self.broker.substrate.scratch_cap = 1_000_000
        s = self.run_job('mkdir "$NSIGHT_OUT/e" && cd "$NSIGHT_OUT/e" && touch $(seq 1 3000); '
                         'sleep 30')
        self.assertEqual(s["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("1000000 bytes", s["reason"])

    def test_too_many_entries_are_killed(self):
        self.enterContext(mock.patch.object(trees, "MAX_ENTRIES", 500))
        s = self.run_job('mkdir "$NSIGHT_OUT/e" && cd "$NSIGHT_OUT/e" && touch $(seq 1 1000); '
                         'sleep 30')
        self.assertEqual(s["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("more than 500", s["reason"])

    def test_a_stalled_poll_does_not_defeat_the_time_limit(self):
        self.pin()
        never = threading.Event()
        self.addCleanup(never.set)
        with mock.patch.object(substrate.nsight_safefs, "tree_usage",
                               side_effect=self.stalled_walks(never)), \
                mock.patch.object(substrate, "POLL_BUDGET_S", 0.2):
            self.broker.substrate.time_limit_s = 1
            s = self.wait(self.submit(["sleep", "30"]))  # the job would run 30 s
        self.assertIn("time limit", s["reason"])
        self.assertEqual(self.containers(), [])

    # Podman's own output is bounded and trimmed.
    def test_podman_output_is_trimmed_after_the_job(self):
        self.pin()  # first: the probe must not print the noisy output too
        self.broker.substrate.log_cap = 1000
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "stdout_bytes": 5000})
        self.run_job("true")
        self.assertLessEqual((self.state / "jobs" / "j0001.log").stat().st_size, 1000)

    def test_podman_output_past_its_cap_kills_the_job(self):
        self.pin()  # first: the probe must not print the noisy output too
        self.broker.substrate.log_cap = 1000
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "stdout_bytes": 5000})
        s = self.run_job("sleep 30")
        self.assertEqual(s["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("output", s["reason"])
        self.assertLessEqual((self.state / "jobs" / "j0001.log").stat().st_size, 1000)

    def test_podman_output_of_both_phases_counts_against_one_cap(self):
        self.pin()
        self.broker.substrate.log_cap = 1000
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "stdout_bytes": 600})
        s = self.run_job("sleep 30", build="true")
        self.assertEqual(s["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("output", s["reason"])
        self.assertEqual(self.phases(), ["build", "run"])
        self.assertLessEqual((self.state / "jobs" / "j0001.log").stat().st_size, 1000)

    # Pin is asynchronous; at most one preparation runs.
    def test_pin_returns_preparing_then_pinned_and_pulls_once(self):
        # The pull lasts until the test releases it: a pin that answers "preparing" did not
        # wait for it.
        release = self.tmp / "pulled"
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "pull_wait": str(release)})
        self.addCleanup(release.touch)
        r = self.ok({"op": "pin", "gpu": "h100-80gb-hbm3"})
        self.assertEqual((r["state"], r["gpu"]), ("preparing", "h100-80gb-hbm3"))
        self.assertEqual(self.ok({"op": "pin", "gpu": "h100-80gb-hbm3"})["state"], "preparing")
        self.assertEqual(self.ok({"op": "describe"})["pinned"]["state"], "preparing")
        self.refused(self.request(), "still being prepared", "nsight-run pin again")
        self.refused({"op": "pin", "gpu": "a100"})
        release.touch()
        r = self.pin()
        self.assertEqual((r["image"], r["digest"]), (RUN_DIGEST, "sha256:" + "ab" * 32))
        self.assertEqual(len(self.calls(["pull"])), 1)
        self.assertEqual(len(self.runs()), 1)

    def test_concurrent_pins_prepare_once(self):
        release = self.tmp / "pulled"
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "pull_wait": str(release)})
        self.addCleanup(release.touch)
        answers = []
        threads = [threading.Thread(target=lambda: answers.append(
            self.broker.handle({"op": "pin", "gpu": "h100-80gb-hbm3"}))) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(answers), 8)
        self.assertTrue(all(a["ok"] and a["state"] == "preparing" for a in answers), answers)
        release.touch()
        self.pin()
        self.assertEqual(len(self.calls(["pull"])), 1)

    def test_a_failed_preparation_surfaces_then_a_retry_runs(self):
        self.fake({"id": IMAGE_ID, "pull_fails": True})
        self.pin_error("cannot pull")
        self.assertFalse((self.state / "pin.json").exists())
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST]})
        self.assertEqual(self.pin()["image"], RUN_DIGEST)
        self.assertEqual(len(self.calls(["pull"])), 2)

    # A container that cannot be removed leaves its scratch alone.
    def test_a_container_that_will_not_go_skips_staging_and_cleanup(self):
        self.pin()
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "rm_fails": True})
        self.broker.substrate.time_limit_s = 1
        s = self.wait(self.submit(["bash", "-c", 'echo x > "$NSIGHT_OUT/a"; sleep 30']))
        self.assertEqual(s["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("could not be removed", s["reason"])
        self.assertIn(["container", "exists", "nsight-local-s1-j0001"], self.calls(["container"]))
        self.assertFalse((self.clone / "out" / "a").exists())
        self.assertTrue((self.state / "scratch" / "j0001").exists())
        self.make_broker()  # removal still fails: the scratch stays
        self.assertTrue((self.state / "scratch" / "j0001").exists())
        # A later broker retries: the container goes, then its scratch.
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST]})
        self.make_broker()
        self.assertFalse((self.state / "scratch" / "j0001").exists())
        self.assertEqual(self.containers(), [])

    def test_a_build_container_that_will_not_go_runs_nothing_more(self):
        self.pin()
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "rm_fails": True})
        self.broker.substrate.build_limit_s = 1
        s = self.wait(self.submit(["true"], build="sleep 30"))
        self.assertEqual(s["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("could not be removed", s["reason"])
        self.assertEqual(self.phases(), ["build"])
        self.assertEqual(self.kept(), [])
        self.assertTrue((self.state / "scratch" / "j0001").exists())

    # Minor: closing is checked under the lock before podman starts.
    def test_a_close_before_the_container_starts_runs_nothing(self):
        self.pin()
        real = trees.stage

        def stage(*a, **kw):
            n = real(*a, **kw)
            self.broker.closing.set()
            return n
        with mock.patch.object(trees, "stage", side_effect=stage):
            s = self.wait(self.submit(["true"]))
        self.assertEqual(self.job_runs(), [])
        self.assertIn("broker stopped", s["reason"])
        self.refused(self.request(), "stopping")

    def test_a_host_mount_in_or_around_the_agents_reach_is_refused(self):
        # The host record is not trusted: the broker checks each mount itself (nsight_pathid),
        # at pin and at submit.
        self.pin()
        for host in (self.clone, self.clone.parent, Path("/")):
            with self.subTest(host=host):
                self.host_json.write_text(json.dumps(
                    {"mounts": [{"host": str(host), "container": "/data"}]}))
                self.refused(self.request(), "host mount")
        self.assertEqual(self.job_runs(), [])

    def test_an_unusable_host_mount_is_refused_clearly(self):
        self.pin()
        self.host_json.write_text(json.dumps(
            {"mounts": [{"host": "/data:/etc", "container": "/data"}]}))
        self.refused(self.request(), "host mount", "/data:/etc")
        self.assertEqual(self.job_runs(), [])


class LogTests(unittest.TestCase):
    def test_the_log_escapes_the_agents_text(self):
        import io
        from contextlib import redirect_stderr
        buf = io.StringIO()
        with redirect_stderr(buf):
            substrate.log("cannot remove out/\x1b]0;title\x07\x1b[2Jx\nforged line")
        self.assertNotIn("\x1b", buf.getvalue())
        self.assertEqual(len(buf.getvalue().splitlines()), 1)


class CacheResetTests(BrokerCase):
    """The cache resets, logs and walks are bounded, removal is verified."""

    def cache(self):
        return self.state / "cache" / cache_key(RUN_DIGEST)

    def test_a_cache_breach_resets_the_cache_and_the_next_job_runs(self):
        self.broker.substrate.cache.cap = 100_000
        s = self.run_job('head -c 1000000 /dev/zero > "$NSIGHT_RT_CACHE/big"; sleep 30')
        self.assertEqual(s["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("the build cache grew past its cap and was reset", s["reason"])
        self.assertIn("cache_reset", [e["event"] for e in self.audit()])
        s = self.run_job('ls -A "$NSIGHT_RT_CACHE" > "$NSIGHT_OUT/listing"')
        self.assertEqual(s["outcome"], nsight_jobs.OK)
        self.assertEqual((self.clone / "out/listing").read_text(), "")

    def test_a_cache_over_its_cap_before_a_job_is_reset_first(self):
        self.pin()
        self.broker.substrate.cache.cap = 100_000
        (self.cache() / "big").write_bytes(b"\0" * 300_000)
        s = self.run_job('ls -A "$NSIGHT_RT_CACHE" > "$NSIGHT_OUT/listing"')
        self.assertEqual(s["outcome"], nsight_jobs.OK)
        self.assertEqual((self.clone / "out/listing").read_text(), "")
        reset = [e for e in self.audit() if e["event"] == "cache_reset"]
        self.assertEqual(len(reset), 1)
        self.assertEqual(reset[0]["id"], "j0001")

    def test_the_cache_has_its_own_entry_cap(self):
        self.enterContext(mock.patch.object(trees, "MAX_ENTRIES", 500))
        s = self.run_job('cd "$NSIGHT_RT_CACHE" && touch $(seq 1 1000) && sleep 1')
        self.assertEqual(s["outcome"], nsight_jobs.OK)
        self.broker.substrate.cache.max_entries = 500
        s = self.run_job('cd "$NSIGHT_RT_CACHE" && touch $(seq 1001 2000); sleep 30')
        self.assertIn("reset", s["reason"])

    def test_ccache_is_told_to_stay_under_half_the_cap(self):
        self.broker.substrate.cache.cap = 4 << 30
        self.run_job("true", build="true")
        for entry in ("build", "run"):
            self.assertEqual(self.seen(entry)[0]["spec"]["ccache_maxsize"], "2048M")

    def test_podman_output_is_checked_every_poll_even_when_a_walk_stalls(self):
        self.pin()
        self.broker.substrate.log_cap = 1000
        # The output comes after the first poll, whose walk then never returns.
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "stdout_bytes": 5000,
                   "stdout_delay": 0.5})
        never = threading.Event()
        self.addCleanup(never.set)
        with mock.patch.object(substrate.nsight_safefs, "tree_usage",
                               side_effect=self.stalled_walks(never)), \
                mock.patch.object(substrate, "POLL_BUDGET_S", 0.2):
            s = self.wait(self.submit(["sleep", "30"]))  # killed long before its 30 s
        self.assertEqual(s["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("output", s["reason"])

    def test_probe_log_starts_empty(self):
        self.broker.substrate.log_cap = 1000
        (self.state / "probe.log").write_bytes(b"x" * 5000)
        # The probe runs until the broker has checked its log's size at least once.
        release = self.tmp / "checked"
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "probe_wait": str(release)})
        self.addCleanup(release.touch)
        real = substrate._size

        def size(path):
            n = real(path)
            if str(path).endswith("probe.log"):
                release.touch()
            return n
        with mock.patch.object(substrate, "_size", side_effect=size):
            self.assertEqual(self.pin()["state"], "pinned")
        self.assertTrue(release.exists(), "the probe's log was never checked")
        self.assertEqual((self.state / "probe.log").read_text(), "probed\n")

    def test_the_probe_log_is_capped(self):
        self.broker.substrate.log_cap = 1000
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "probe_rc": 1,
                   "stdout_bytes": 900})
        self.pin_error("failed")
        self.assertLessEqual((self.state / "probe.log").stat().st_size, 1000)

    def test_two_walks_out_of_time_in_a_row_are_a_breach(self):
        self.pin()
        with mock.patch.object(substrate.nsight_safefs, "tree_usage",
                               return_value=(0, 0, nsight_safefs.INCOMPLETE)):
            s = self.wait(self.submit(["sleep", "30"]))
        self.assertEqual(s["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("could not measure", s["reason"])

    def test_a_podman_client_that_dies_leaves_no_container_behind(self):
        self.pin()
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "client_dies": True})
        s = self.wait(self.submit(["sleep", "30"]))
        self.assertEqual(s["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("nsight-local-s1-j0001", [c[-1] for c in self.calls(["rm"])])
        self.assertEqual(self.containers(), [])

    def test_an_exists_error_is_not_gone(self):
        self.pin()
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "exists_rc": 125})
        self.broker.substrate.time_limit_s = 1
        s = self.wait(self.submit(["sleep", "30"]))
        self.assertIn("could not be removed", s["reason"])
        self.assertTrue((self.state / "scratch" / "j0001").exists())


class LeftoverContainerTests(BrokerCase):
    """A leftover container blocks submit and resets; resets that fail say so."""

    def cache(self):
        return self.state / "cache" / cache_key(RUN_DIGEST)

    def setUp(self):
        super().setUp()
        alarm_guard(self, 60)  # a hang fails the test, not the run

    def leave_container(self):
        """j0001 ends with its container left behind (rm fails)."""
        self.pin()
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "rm_fails": True})
        self.broker.substrate.time_limit_s = 1
        s = self.wait(self.submit(["sleep", "30"]))
        self.assertIn("could not be removed", s["reason"])
        self.broker.substrate.time_limit_s = 3600

    def test_a_leftover_container_blocks_submit_until_it_is_gone(self):
        self.leave_container()
        self.refused(self.request(), "could not be removed", "podman rm -f nsight-local-s1-j0001")
        # It goes (the fake lets rm work, and the operator removed it): submit is allowed.
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST]})
        subprocess.run([str(self.bin / "podman"), "rm", "-f", "nsight-local-s1-j0001"])
        self.assertEqual(self.wait(self.submit(["true"]))["outcome"], nsight_jobs.OK)
        self.assertNotIn("left", json.loads((self.state / "jobs" / "j0001.json").read_text()))
        self.assertIn("left_gone", [e["event"] for e in self.audit()])

    def test_no_pre_run_reset_while_a_leftover_container_exists(self):
        self.leave_container()
        self.broker.substrate.cache.cap = 100_000
        (self.cache() / "big").write_bytes(b"\0" * 300_000)
        # The leftover container may still write the cache: no job runs, so none resets it.
        self.refused(self.request(), "nsight-local-s1-j0001")
        self.assertTrue((self.cache() / "big").exists())
        self.assertNotIn("cache_reset", [e["event"] for e in self.audit()])

    def failing_cache_removal(self):
        real = nsight_safefs.remove_tree

        def remove_tree(path, *a, **kw):
            if Path(path) == self.cache():
                return ["cannot remove big: Operation not permitted"]
            return real(path, *a, **kw)
        pt = mock.patch.object(substrate.nsight_safefs, "remove_tree", side_effect=remove_tree)
        pt.start()
        self.addCleanup(pt.stop)

    def test_a_failed_reset_after_a_breach_is_reported(self):
        self.pin()
        self.failing_cache_removal()
        self.broker.substrate.cache.cap = 100_000
        s = self.run_job('head -c 1000000 /dev/zero > "$NSIGHT_RT_CACHE/big"; sleep 30')
        self.assertIn("could not be reset", s["reason"])
        self.assertIn(str(self.cache()), s["reason"])
        self.assertNotIn("was reset", s["reason"])
        reset = [e for e in self.audit() if e["event"] == "cache_reset"]
        self.assertEqual([(e["ok"], e["leftovers"]) for e in reset], [(False, 1)])

    def test_a_failed_pre_run_reset_fails_the_job_without_running_it(self):
        self.pin()
        self.failing_cache_removal()
        self.broker.substrate.cache.cap = 100_000
        (self.cache() / "big").write_bytes(b"\0" * 300_000)
        s = self.run_job("true")
        self.assertEqual(s["outcome"], nsight_jobs.INFRA_FAILURE)
        self.assertIn("could not be reset", s["reason"])
        self.assertEqual(self.job_runs(), [])

    def test_the_reset_note_matches_the_breach(self):
        self.broker.substrate.cache.max_entries = 500
        s = self.run_job('cd "$NSIGHT_RT_CACHE" && touch $(seq 1 1000); sleep 30')
        self.assertIn("the build cache held too many entries and was reset", s["reason"])
        self.assertNotIn("grew past its cap", s["reason"])
        self.pin()
        cache = str(self.cache())

        def usage(root, *a, **kw):  # only the cache's walks run out of time
            return (0, 0, nsight_safefs.INCOMPLETE if str(root) == cache else None)
        with mock.patch.object(substrate.nsight_safefs, "tree_usage", side_effect=usage), \
                mock.patch.object(substrate, "POLL_BUDGET_S", 0.2):
            self.broker.substrate.cache.max_entries = 1000000
            s = self.wait(self.submit(["sleep", "30"]))
        self.assertIn("could not be measured in time and was reset", s["reason"])

    def test_a_cache_breach_seen_as_podman_exits_still_resets(self):
        """Deterministic: the watcher records a cache breach, then lets the job end; the poll
        loop sees podman's exit first and must still report the breach."""
        self.pin()
        cache = self.broker.substrate.cache.dir(RUN_DIGEST)
        flag = self.tmp / "go"
        ws = self.tmp / "ws-direct"
        ws.mkdir()

        def watch(watched, stop, breach):
            breach.append(("the job wrote more than 1 bytes to the build cache", "bytes"))
            flag.touch()
        self.broker.substrate.watch = watch
        self.broker.substrate.poll_s = 30  # the poll loop only ever sees the exit
        # Bounded (about 30 s): if the flag never appears, or this test process is killed, the
        # stand-in must still end by itself. run_container starts it in its own session, so it
        # outlives the test; an unbounded loop here once ran for three days.
        cmd = ["bash", "-c",
               'i=0; while [ ! -e "$0" ] && [ $i -lt 3000 ]; do sleep 0.01; i=$((i+1)); done',
               str(flag)]
        rc, cause, reason, gone, cache_why = self.broker.substrate.run_container(
            cmd, "nsight-local-s1-direct", self.tmp / "direct.log",
            self.broker.substrate.watched(ws, cache), 3600, threading.Event())
        self.assertEqual((rc, cause, reason, gone, cache_why), (0, None, None, True, "bytes"))


class PollBudgetTests(BrokerCase):
    """Each usage walk's deadline is this module's POLL_BUDGET_S, read at call time by watch
    and cache_over, so a patch of `substrate.POLL_BUDGET_S` reaches both (they stay in
    the module the tests patch). The stalled-walk tests above cannot show it: their
    walks ignore the deadline they are given, and the time limit ends the job anyway."""

    BUDGET = 1234.5

    def budgets(self, run, stop=None, walks=2):
        """[(root, seconds left before its deadline)] for every walk `run` starts; `stop` is
        set once `walks` walks (one poll of watch) were seen."""
        seen = []

        def usage(root, entries, *, deadline):  # no default: a walk without one is a TypeError
            seen.append((str(root), deadline - time.monotonic()))
            if stop is not None and len(seen) == walks:
                stop.set()
            return 0, 0, None
        with mock.patch.object(substrate.nsight_safefs, "tree_usage", side_effect=usage), \
                mock.patch.object(substrate, "POLL_BUDGET_S", self.BUDGET):
            run()
        return seen

    def assert_budget(self, seen, roots):
        self.assertEqual([root for root, _ in seen], [str(r) for r in roots])
        for root, left in seen:
            self.assertGreater(left, self.BUDGET - 60, root)
            self.assertLessEqual(left, self.BUDGET, root)

    def test_watch_gives_each_walk_the_module_budget(self):
        ws, cache = self.tmp / "ws-budget", self.tmp / "cache-budget"
        stop, breach = threading.Event(), []
        self.broker.substrate.poll_s = 0.01
        seen = self.budgets(lambda: self.broker.substrate.watch(self.broker.substrate.watched(ws, cache), stop,
                                                      breach), stop)
        self.assertEqual(breach, [])
        self.assert_budget(seen, [ws, cache])

    def test_watch_measures_the_trees_being_built_in_the_build_phase(self):
        ws, cache, building = (self.tmp / n for n in ("ws-budget", "cache-budget", "b"))
        stop, breach = threading.Event(), []
        self.broker.substrate.poll_s = 0.01
        seen = self.budgets(lambda: self.broker.substrate.watch(
            self.broker.substrate.watched(ws, cache, building), stop, breach), stop, walks=3)
        self.assertEqual(breach, [])
        self.assert_budget(seen, [ws, cache, building])
        self.assertEqual([(w[1], w[3], w[4]) for w in self.broker.substrate.watched(ws, cache, building)],
                         [(self.broker.substrate.scratch_cap, "its results", False),
                          (self.broker.substrate.cache.cap, "the build cache", True),
                          (self.broker.substrate.builds.cap, "its builds", False)])

    def test_cache_over_gives_its_walk_the_module_budget(self):
        cache = self.tmp / "cache-budget"
        result = []
        seen = self.budgets(lambda: result.append(self.broker.substrate.cache.over(cache, substrate.POLL_BUDGET_S)))
        self.assertEqual(result, [None])
        self.assert_budget(seen, [cache])


class CoreHookTests(BrokerCase):
    """The broker core's paths as the Local substrate drives them: what
    no other test reaches."""

    def test_a_record_that_cannot_be_reaped_is_logged_and_the_broker_starts(self):
        jobs = self.state / "jobs"
        (jobs / "j0009.json").write_text("{garbled")
        (jobs / "j0010.json").write_text(json.dumps({"id": "j0010", "request": [1]}))
        for name in ("j0009", "j0010"):
            (self.state / "scratch" / name / "res").mkdir(parents=True)
        with mock.patch.object(broker, "log") as log:
            b = self.make_broker()  # one stuck record never stops the broker starting
        lines = [c.args[0] for c in log.call_args_list]
        prefix = "cannot reap j0009: JSONDecodeError: "
        self.assertTrue([line for line in lines if line.startswith(prefix)], lines)
        # stuck: its scratch tree stays for the operator
        self.assertTrue((self.state / "scratch" / "j0009").is_dir())
        # A record whose request is garbled is still finished as a failure, and cleaned up.
        self.assertEqual(b.handle({"op": "wait", "id": "j0010"})["summary"]["outcome"],
                         nsight_jobs.INFRA_FAILURE)
        self.assertFalse((self.state / "scratch" / "j0010").exists())
        self.assertEqual(b.seq, 10)

    def test_the_record_saved_at_submit_and_the_running_state(self):
        self.pin()
        job_id = self.submit(["sleep", "30"], out="o", workspace="src")
        self.assertTrue(self.until(lambda: json.loads(
            (self.state / "jobs" / ("%s.json" % job_id)).read_text())["state"] == "running"))
        record = json.loads((self.state / "jobs" / ("%s.json" % job_id)).read_text())
        self.assertEqual(set(record), {"id", "state", "request", "submitted", "handle"})
        self.assertEqual((record["id"], record["state"], record["handle"]),
                         (job_id, "running", "nsight-local-s1-%s" % job_id))
        self.assertEqual(record["request"],
                         {"trees": [{"workspace": "src"}], "inputs": [], "build": None,
                          "argv": ["sleep", "30"], "rounds": 1, "out": "o", "time_min": None})
        r = self.ok({"op": "wait", "id": job_id, "timeout_s": 0})
        self.assertEqual((r["state"], r["submitted"]), ("running", record["submitted"]))
        self.assertNotIn("summary", r)

    def test_close_kills_the_running_container_itself_outside_the_lock(self):
        self.pin()
        self.broker.substrate.poll_s = 30  # the job's own loop would notice `closing` only this late
        real, seen = self.broker.substrate.podman.kill, []

        def kill(proc, name):
            if threading.current_thread() is threading.main_thread():
                seen.append((name, self.broker.substrate.lock.locked()))
            return real(proc, name)
        self.broker.substrate.podman.kill = kill
        job_id = self.submit(["sleep", "30"])
        self.assertTrue(self.until(lambda: self.broker.substrate.running))
        self.broker.close()
        self.assertEqual(seen, [("nsight-local-s1-%s" % job_id, False)])
        self.assertIn("broker stopped", self.wait(job_id)["reason"])

    def test_close_during_the_build_phase_stops_the_job_before_its_run(self):
        self.pin()
        job_id = self.submit(["true"], build="sleep 30")
        self.assertTrue(self.until(lambda: self.containers() == ["nsight-local-s1-%s" % job_id]))
        self.broker.close()
        s = self.wait(job_id)
        self.assertIn("broker stopped", s["reason"])
        self.assertEqual(self.phases(), ["build"])
        self.assertEqual(self.containers(), [])
        self.assertEqual(self.kept(), [])

    def test_an_unhashable_op_is_an_unknown_op(self):
        for op, shown in (([1], "[1]"), ({"a": 1}, "{'a': 1}"), ([], "[]")):
            with self.subTest(op=op):
                self.assertEqual(self.call({"op": op}),
                                 {"ok": False, "error": "unknown op %s" % shown})


class FileListMemoryAndRootTests(BrokerCase):
    """Bounded file lists, the memory cap, the /root measure, rootless at submit."""

    def setUp(self):
        super().setUp()
        alarm_guard(self, 120)

    # A job's file list is bounded.
    def test_too_many_files_in_the_session_are_refused(self):
        self.pin()
        self.enterContext(mock.patch.object(trees, "MAX_ENTRIES", 5))
        (self.clone / "many").mkdir()
        for i in range(10):
            (self.clone / "many" / ("f%d" % i)).write_text("x")
        s = self.wait(self.submit(["true"]))
        self.assertEqual((s["outcome"], s["exit_code"]),
                         (nsight_jobs.REJECTED, nsight_jobs.EXIT_REJECTED))
        self.assertIn("at most 5 can be sent", s["reason"])
        self.assertEqual(self.job_runs(), [])

    def test_too_many_files_in_a_workspace_are_refused_early(self):
        self.pin()
        self.enterContext(mock.patch.object(trees, "MAX_ENTRIES", 5))
        (self.clone / "w").mkdir()
        for i in range(10):
            (self.clone / "w" / ("f%d" % i)).write_text("x")
        seen = []
        real = trees.iter_files

        def spy(root):
            for rel in real(root):
                seen.append(rel)
                yield rel
        with mock.patch.object(trees, "iter_files", side_effect=spy):
            s = self.wait(self.submit(["true"], workspace="w"))
        self.assertIn("at most 5 can be sent", s["reason"])
        self.assertEqual(len(seen), 6)  # the walk stopped at the first file past the cap
        self.assertEqual(self.job_runs(), [])

    # D: production jobs have a memory cap.
    def test_the_default_memory_cap_is_three_quarters_of_the_host(self):
        with mock.patch.object(broker, "mem_total_kib", return_value=16 << 20):
            self.assertEqual(broker.default_memory(), "12288m")
        with mock.patch.object(broker, "mem_total_kib", return_value=1000001):
            self.assertEqual(broker.default_memory(), "732m")  # 750000.75 KiB, floored to MiB
        with mock.patch.object(broker, "mem_total_kib", return_value=None):
            self.assertIsNone(broker.default_memory())

    def test_mem_total_reads_meminfo(self):
        info = self.tmp / "meminfo"
        info.write_text("MemTotal:       16303360 kB\nMemFree:         1000 kB\n")
        self.assertEqual(broker.mem_total_kib(str(info)), 16303360)
        info.write_text("garbage\n")
        self.assertIsNone(broker.mem_total_kib(str(info)))
        self.assertIsNone(broker.mem_total_kib(str(self.tmp / "missing")))

    def test_the_memory_option(self):
        with mock.patch.object(broker, "mem_total_kib", return_value=16 << 20):
            self.assertEqual(broker.memory_option(None), "12288m")
            self.assertEqual(broker.memory_option("24g"), "24g")
            self.assertEqual(broker.memory_option("512M"), "512m")
            for off in ("0", "none", "None", 0):
                self.assertIsNone(broker.memory_option(off))
            for bad in ("lots", "-1g", "12gb", "1.5g", "", "--privileged", 24, True):
                with self.subTest(bad), self.assertRaises(ValueError):
                    broker.memory_option(bad)

    def test_the_memory_cap_reaches_every_run(self):
        b = self.make_broker(memory="5g")
        self.serve(b)
        self.run_job("true", build="true")
        runs = self.runs()
        self.assertEqual([c[-1].rsplit("/", 1)[-1] for c in runs], ["probe", "build", "run"])
        for cmd in runs:
            self.assertEqual(cmd[cmd.index("--memory") + 1], "5g")

    # H: the pin's /root measure is bounded.
    def test_the_root_measure_is_bounded(self):
        cmd = podman.home_size_command(podman="podman", name="n", image="img")
        head = cmd[:cmd.index("img")]
        self.assertEqual(head[head.index("--timeout") + 1], "60")
        self.assertEqual(head[head.index("--memory") + 1], "256m")

    def test_a_huge_root_is_refused(self):
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "root_kib": 4194305})
        self.pin_error("the image's /root holds 4.0 GiB", "at every start",
                       "keep tools out of /root")
        self.assertEqual(self.runs(), [])
        self.assertFalse((self.state / "pin.json").exists())

    def test_a_root_at_the_cap_pins(self):
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "root_kib": 4194304})
        self.assertEqual(self.pin()["home_kib"], 4194304)

    def test_a_failed_measure_removes_its_container(self):
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "root_kib": "du: error"})
        self.pin_error("cannot measure /root")
        calls = self.calls()
        du = max(i for i, c in enumerate(calls) if c[:1] == ["run"])
        self.assertIn(["rm", "-f", "-t", "0", "nsight-local-s1-home"], calls[du + 1:])

    # Rootless is checked again by a restarted broker.
    def test_a_restarted_broker_refuses_submit_on_rootful_podman(self):
        self.pin()
        self.fake({"id": IMAGE_ID, "digests": [RUN_DIGEST], "rootless": "false"})
        b = self.make_broker()
        with self.assertRaises(nsightbrokers.wire.BadRequest) as cm:
            b.handle(self.request())
        self.assertIn("rootful", str(cm.exception))
        self.assertEqual(self.job_runs(), [])

    def test_rootless_is_asked_once_across_pin_and_submits(self):
        self.run_job("true")
        self.run_job("true")
        self.assertEqual(len(self.calls(["info"])), 1)

    # J: an image's VOLUME never becomes a writable, unwatched anonymous volume.
    def test_image_volumes_are_ignored(self):
        cmd = build()
        self.assertIn("--image-volume=ignore", cmd[:cmd.index("localhost/env:abc")])


class MainTests(unittest.TestCase):
    def test_the_executable_runs_the_module(self):
        proc = subprocess.run([str(HOST / "broker"), "--help"],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--session", proc.stdout)
        self.assertIn("--builds-cap", proc.stdout)

    def test_stale_socket_replaced_and_sigterm_shuts_down(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        tmp = Path(d.name).resolve()
        clone = make_clone(tmp / "clone")
        home = tmp / "home"
        (home / "sessions" / "s1").mkdir(parents=True)
        (home / "sessions" / "s1" / "environment.json").write_text(json.dumps(
            {"reference": REF}))
        sock = clone / ".nsight" / "local.sock"
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(str(sock))
        stale.close()  # the file stays, nobody listens
        env = dict(os.environ, NSIGHT_HOME=str(home), NSIGHT_LOCAL_PODMAN="/nonexistent/podman",
                   NSIGHT_LOCAL_NVIDIA_SMI="/nonexistent/nvidia-smi")
        proc = subprocess.Popen([sys.executable, str(HOST / "broker"),
                                 "--session", "s1", "--clone", str(clone),
                                 "--no-gpu", "--memory", "3g", "--builds-cap", "2g"], env=env,
                                stderr=subprocess.PIPE)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        r = None
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                s.connect(str(sock))
                s.sendall(b'{"op": "describe"}\n')
                with s.makefile() as f:
                    r = json.loads(f.readline())
                break
            except (OSError, ValueError):
                time.sleep(0.1)
            finally:
                s.close()
        self.assertIsNotNone(r)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["session"], "s1")
        self.assertTrue((home / "local" / "sessions" / "s1").is_dir())
        self.assertTrue((home / "local" / "sessions" / "s1" / "builds").is_dir())
        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(timeout=20), 0)
        self.assertIn("job memory cap: 3g", proc.stderr.read().decode())
        proc.stderr.close()
        self.assertFalse(sock.exists())

    def test_a_bad_builds_cap_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            proc = subprocess.run([sys.executable, str(HOST / "broker"), "--session", "s1",
                                   "--clone", d, "--builds-cap", "lots"],
                                  env=dict(os.environ, NSIGHT_HOME=d), capture_output=True,
                                  text=True, timeout=30)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("a size is a number of bytes", proc.stderr)


class HostConfigTest(unittest.TestCase):
    """$NSIGHT_HOME/local/config.json: the operator's caps for this host's local brokers."""

    def test_sizes_and_settings(self):
        self.assertEqual(broker.size_option("40g"), 40 << 30)
        self.assertEqual(broker.size_option(4096), 4096)
        for bad in ("4.5g", "-1", "10 gb", ""):
            with self.subTest(bad), self.assertRaises(ValueError):
                broker.size_option(bad)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config.json"
            self.assertEqual(broker.host_config(path), {})
            path.write_text('{"cache_cap": "40g", "builds_cap": "100g", "scratch_cap": "8g", '
                            '"memory": "24g"}')
            self.assertEqual(broker.host_config(path), {"cache_cap": "40g", "builds_cap": "100g",
                                                        "scratch_cap": "8g", "memory": "24g"})
            for text in ('{"cache_cap": "40g", "cachecap": 1}', '{"buildscap": "1g"}', "[1]",
                         "{"):
                path.write_text(text)
                with self.subTest(text), self.assertRaises(ValueError):
                    broker.host_config(path)

    def test_the_builds_cap_bounds_the_kept_builds(self):
        with tempfile.TemporaryDirectory() as d:
            b = broker.local_broker("s1", d, Path(d) / "state", builds_cap=12345, no_gpu=True,
                                   podman="/nonexistent/podman")
            self.addCleanup(b.close)
            self.assertEqual((b.substrate.builds.cap, b.substrate.builds.cap), (12345, 12345))
            b = broker.local_broker("s1", d, Path(d) / "state2", no_gpu=True,
                                   podman="/nonexistent/podman")
            self.addCleanup(b.close)
            self.assertEqual(b.substrate.builds.cap, 50 << 30)


if __name__ == "__main__":
    unittest.main()
