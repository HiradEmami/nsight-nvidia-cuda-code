#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for a session's agent backend in bin/nsight: `create --backend`, and what `resume` and
`review` start for a Codex session (host.json `backend`) and a Claude one. podman is a stub that
records how it was run and finds no running agent.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import configure_provider, fake_programs, installed_libexec, logging_podman

REPO = Path(__file__).resolve().parent.parent
NSIGHT = REPO / "bin" / "nsight"
NAME = "calm-wide-river"
MAIN_ID = "0b6e1d2c-3f4a-4b5c-8d9e-0123456789ab"

# The proxy's readiness check (`podman exec ... iptables`) looks for its DROP rule.
PODMAN = logging_podman('[ "$1" = exec ] && echo DROP\n')


class SessionBackend(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.home, self.sessions = base / "home", base / "sessions"
        self.bin, self.log = base / "bin", base / "podman.log"
        fake_programs(self.bin, podman=PODMAN, clear="#!/bin/sh\n", tput="#!/bin/sh\n")
        (self.sessions / NAME / ".nsight").mkdir(parents=True)
        (self.home / "sessions" / NAME).mkdir(parents=True)
        configure_provider(self.home)
        self.libexec = installed_libexec(base)

    def session(self, **meta):
        (self.home / "sessions" / NAME / "host.json").write_text(json.dumps(
            {"name": NAME, "source": "/src/repo", "branch": "nsight/" + NAME, **meta}))
        (self.home / "sessions" / NAME / "main-agent-id").write_text(MAIN_ID + "\n")
        projects = self.home / "projects" / ("-home-nsight-user--nsight-sessions-" + NAME)
        projects.mkdir(parents=True, exist_ok=True)
        (projects / (MAIN_ID + ".jsonl")).write_text("{}\n")

    def nsight(self, *args):
        return subprocess.run(["bash", str(NSIGHT), *args], capture_output=True, text=True, env={
            "PATH": "%s:%s:/usr/bin:/bin" % (self.bin, Path(sys.executable).parent), "HOME": self._tmp.name, "TERM": "dumb",
            "NSIGHT_HOME": str(self.home), "NSIGHT_SESSIONS": str(self.sessions),
            "NSIGHT_LIBEXEC": str(self.libexec), "PODMAN_LOG": str(self.log)})

    def agent_run(self):
        """The `podman run` that started the agent container: (its env, its arguments)."""
        line = next(l for l in self.log.read_text().splitlines()
                    if l.startswith("run -it") and " nsight-agent-base" in l)
        env = line.split(" nsight-agent-base")[0]
        return env, line.split(" nsight-agent-base", 1)[1].split()

    def test_a_codex_session_resumes_codex(self):
        self.session(backend="codex")
        self.nsight("session", "resume", NAME)
        env, args = self.agent_run()
        self.assertIn("NSIGHT_BACKEND=codex", env)
        self.assertEqual(args, ["--codex", "resume"])

    def test_a_codex_session_is_reviewed_by_codex(self):
        self.session(backend="codex")
        self.nsight("session", "review", NAME)
        env, args = self.agent_run()
        self.assertIn("NSIGHT_BACKEND=codex", env)
        self.assertEqual(args, ["--codex", "review"])

    def test_a_session_that_names_no_backend_is_claude(self):
        self.session()
        self.nsight("session", "resume", NAME)
        env, args = self.agent_run()
        self.assertIn("NSIGHT_BACKEND=claude", env)
        self.assertEqual(args[:3], ["--dangerously-skip-permissions", "--agent", "orchestrator"])

    def test_a_session_yaml_its_tools_cannot_read_is_not_restarted(self):
        self.session()
        (self.sessions / NAME / ".nsight" / "session.yaml").write_text(
            "schema: 1\nlimits:\n  max_cycles: 3\n  max_cost_usd: 5\n")
        r = self.nsight("session", "resume", NAME, "--headless")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("unknown fields 'limits.max_cycles', 'limits.max_cost_usd'", r.stderr)
        self.assertIn("is not restarted: fix", r.stderr)
        self.assertFalse(self.log.exists() and [
            l for l in self.log.read_text().splitlines() if l.startswith(("pod", "run"))])

    def test_create_refuses_an_unknown_backend(self):
        r = self.nsight("session", "create", self._tmp.name, "--backend", "gpt",
                     "--environment", "x")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--backend requires claude or codex", r.stderr)

    def test_create_refuses_an_inference_cap_on_an_unpriced_preset_before_cloning(self):
        base = Path(self._tmp.name)
        src = base / "src"
        subprocess.run(["git", "init", "-q", str(src)], check=True)
        subprocess.run(["git", "-C", str(src), "-c", "user.email=t@example.com", "-c", "user.name=t",
                        "commit", "-q", "--allow-empty", "-m", "init"], check=True)
        spec = base / "run.yaml"
        spec.write_text("limits:\n  cost_usd:\n    inference: 3\n")
        before = (sorted(p.name for p in self.sessions.iterdir()),
                  sorted(p.name for p in (self.home / "sessions").iterdir()))
        for cap_args in (["--cost-budget", "inference=20"], ["--spec", str(spec)]):
            with self.subTest(cap_args=cap_args):
                r = self.nsight("session", "create", str(src), "--environment", "nvcr.io/nvidia/cuda:13",
                             *cap_args)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertIn("preset claude/gateway has no [prices]", r.stderr)
                self.assertIn("drop --cost-budget inference=", r.stderr)
                self.assertNotIn("cloning", r.stdout)
                self.assertEqual((sorted(p.name for p in self.sessions.iterdir()),
                                  sorted(p.name for p in (self.home / "sessions").iterdir())), before)
        self.assertFalse(self.log.exists())  # no pod either


if __name__ == "__main__":
    unittest.main()
