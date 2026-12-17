#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""What `nsight session share` takes of the local broker's per-session state: its log, the pin, the
pin's probe records, the audit log and each job's record and log; never its build cache, kept
builds or scratch, and never a link.
"""
import io
import json
import os
import tarfile
import tempfile
import unittest
from pathlib import Path

from tests.limits import run_limited

LOCAL = Path(__file__).resolve().parent.parent
REPO_ROOT = LOCAL.parents[1]

SHARE = REPO_ROOT / "libexec" / "nsight-session-share"
NAME = "test-session"
SLUG = "-home-nsight-user--nsight-sessions-" + NAME


class ShareLocal(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.nsight_home, self.sessions = root / "nsight", root / "sessions"
        (self.sessions / NAME / ".nsight").mkdir(parents=True)
        (self.nsight_home / "sessions" / NAME).mkdir(parents=True)
        (self.nsight_home / "sessions" / NAME / "host.json").write_text(json.dumps({"name": NAME}))
        project = self.nsight_home / "projects" / SLUG
        project.mkdir(parents=True)
        (project / "orch.jsonl").write_text('{"content": "ok"}\n')
        self.broker = self.nsight_home / "local" / "sessions" / NAME

    def share(self):
        env = {**os.environ, "NSIGHT_HOME": str(self.nsight_home), "NSIGHT_SESSIONS": str(self.sessions),
               "NSIGHT_INTEGRATIONS": str(LOCAL.parent)}
        out = run_limited([str(SHARE), NAME], env=env, timeout=60, text=False)
        self.assertEqual(out.returncode, 0, out.stderr.decode())
        return tarfile.open(fileobj=io.BytesIO(out.stdout), mode="r:gz")

    def test_the_records_come_along_but_not_the_cache_or_scratch(self):
        for rel in ["broker.log", "pin.json", "probed.json", "probe.log", "audit.jsonl",
                    "jobs/j0003.json", "jobs/j0003.log", "broker.pid", "start.lock",
                    "cache/nvcr.io_x/ccache/a/b", "scratch/j0004/res/out/big",
                    "builds/0123456789abcdef01234567/a.o", "builds/index.json",
                    "builds/.building/j0004-0/a.o"]:
            (self.broker / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.broker / rel).write_text("x\n")
        with self.share() as tar:
            files = {m.name.split("/local-broker/", 1)[1] for m in tar.getmembers()
                     if m.isfile() and "/local-broker/" in m.name}
        self.assertEqual(files, {"broker.log", "pin.json", "probed.json", "probe.log",
                                 "audit.jsonl", "jobs/j0003.json", "jobs/j0003.log"})

    def test_the_pins_probe_records_come_along(self):
        for rel in ("pin.json", "probed.json", "probe.log"):
            (self.broker / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.broker / rel).write_text("x\n")
        with self.share() as tar:
            files = {m.name.split("/local-broker/", 1)[1] for m in tar.getmembers()
                     if m.isfile() and "/local-broker/" in m.name}
        self.assertEqual(files, {"pin.json", "probed.json", "probe.log"})

    def test_a_link_in_its_state_is_neither_followed_nor_kept(self):
        secret = Path(self._tmp.name) / "secret"
        secret.write_text("operator secret\n")
        (self.broker / "jobs").mkdir(parents=True)
        os.symlink(secret, self.broker / "broker.log")
        os.symlink(secret, self.broker / "jobs" / "j0001.log")
        with self.share() as tar:
            names = [m.name for m in tar.getmembers()]
            text = b"".join(tar.extractfile(m).read() for m in tar.getmembers() if m.isfile())
        self.assertFalse([n for n in names if n.endswith(("broker.log", "j0001.log"))])
        self.assertNotIn(b"operator secret", text)


if __name__ == "__main__":
    unittest.main()
