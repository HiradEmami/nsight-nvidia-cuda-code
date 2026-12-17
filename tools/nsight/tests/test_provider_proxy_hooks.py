#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""An integration's `proxy` hook adds to the session's credential proxy: `nsight-provider prepare`
runs each one and merges its routes, and its allowlist's host patterns as tinyproxy regexes, into
the session's files, and writes its agent variables to `env.d/<integration>.env`. A hook that
fails stops the launch with its message; one with nothing to add (not set up) adds nothing.
"""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CLI = REPO / "libexec" / "nsight-provider"
NAME = "demo-session"

ROUTE = {"name": "svc", "listen": 8290, "upstream_host": "svc.example.com", "upstream_prefix": "",
         "path_allow": ["/api/"], "auth": {"kind": "client_credentials"},
         "credentials_file": "/credentials/svc/account.json"}
GOOD = {"routes": [ROUTE], "allowlist": ["svc.example.com", "*.cdn.example.com"],
        "env": {"SVC_URL": "http://127.0.0.1:8290", "SVC_TOKEN": "PLACEHOLDER"}}


class Hooks(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.home = self.base / "home"
        (self.home / "sessions" / NAME).mkdir(parents=True)
        (self.home / "provider").mkdir()
        (self.home / "provider" / "claude.toml").write_text('preset = "anthropic"\ncredential = "api-key"\n')
        d = self.home / "credentials" / "claude"
        d.mkdir(parents=True, mode=0o700)
        (d / "secret").write_text("sk-ant-test-0123456789\n")
        (d / "secret").chmod(0o600)

    def hook(self, name="svc", body=None, exit_code=0, stderr=""):
        d = self.base / "integrations" / name
        (d / "host").mkdir(parents=True, exist_ok=True)
        (d / "integration.toml").write_text(
            'name = "%s"\ndescription = "a service"\n[host]\nproxy = "host/proxy"\n' % name)
        script = d / "host" / "proxy"
        out = json.dumps(body if body is not None else {})
        script.write_text("#!/bin/sh\necho %r\necho %r >&2\nexit %d\n" % (out, stderr, exit_code))
        script.chmod(0o755)

    def prepare(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("NSIGHT_")}
        env.update(NSIGHT_HOME=str(self.home), NSIGHT_INTEGRATIONS=str(self.base / "integrations"))
        return subprocess.run([sys.executable, str(CLI), "prepare", NAME, "claude"],
                              capture_output=True, text=True, env=env, timeout=60)

    @property
    def d(self):
        return self.home / "sessions" / NAME

    def test_a_hooks_route_allowlist_and_env_reach_the_session_files(self):
        self.hook(body=GOOD)
        r = self.prepare()
        self.assertEqual(r.returncode, 0, r.stderr)
        routes = json.loads((self.d / "routes.json").read_text())["routes"]
        self.assertEqual([x["name"] for x in routes], ["claude", "svc"])
        self.assertEqual((self.d / "allowlist.derived").read_text().splitlines()[1:],
                         ["^svc\\.example\\.com$", "^.+\\.cdn\\.example\\.com$"])
        env = self.d / "env.d" / "svc.env"
        self.assertEqual(stat.S_IMODE(env.stat().st_mode), 0o600)
        self.assertEqual(env.read_text(), "SVC_TOKEN=PLACEHOLDER\nSVC_URL=http://127.0.0.1:8290\n")

    def test_a_hook_with_nothing_to_add_adds_nothing_and_clears_what_it_left_before(self):
        self.hook(body=GOOD)
        self.assertEqual(self.prepare().returncode, 0)
        self.hook(body={})
        self.assertEqual(self.prepare().returncode, 0)
        self.assertEqual([x["name"] for x in json.loads((self.d / "routes.json").read_text())["routes"]],
                         ["claude"])
        self.assertFalse((self.d / "env.d" / "svc.env").exists())
        self.assertNotIn("svc.example.com", (self.d / "allowlist.derived").read_text())

    def test_a_failing_hook_stops_prepare_with_its_message(self):
        self.hook(body={}, exit_code=1, stderr="svc is half set up; run 'nsight configure svc'")
        r = self.prepare()
        self.assertEqual(r.returncode, 1)
        self.assertIn("run 'nsight configure svc'", r.stderr)
        self.assertIn("svc", r.stderr)

    def test_a_malformed_answer_is_refused(self):
        for bad in ({"routes": "x"}, {"routes": [], "env": {"A": 1}}, {"routes": [], "env": {"bad name": "x"}},
                    {"allowlist": [1]}, {"allowlist": "svc.example.com"}, {"allowlist": [".*"]},
                    {"allowlist": ["^svc\\.example\\.com$"]}, {"surprise": 1}, {"routes": [ROUTE, ROUTE]},
                    {"routes": [dict(ROUTE, name="claude")]}):
            with self.subTest(bad=bad):
                self.hook(body=bad)
                r = self.prepare()
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn("svc", r.stderr)

    def test_the_secret_in_a_credentials_file_is_never_in_the_session_files(self):
        self.hook(body=GOOD)
        self.assertEqual(self.prepare().returncode, 0)
        for f in self.d.rglob("*"):
            if f.is_file():
                self.assertNotIn("sk-ant-test-0123456789", f.read_text(), msg=str(f))


if __name__ == "__main__":
    unittest.main()
