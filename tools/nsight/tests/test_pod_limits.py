#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""libexec/nsight-pod-limits: the agent's and proxy's resource-limit flags, the operator's
overrides in $NSIGHT_HOME/config.json, and the limits a host cannot apply left out.
"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
LIMITS = REPO / "libexec" / "nsight-pod-limits"

# `podman info` answers $PODMAN_INFO; exits 1 when it is empty.
PODMAN = '#!/bin/sh\n[ -n "$PODMAN_INFO" ] || exit 1\nprintf "%s" "$PODMAN_INFO"\n'
ALL = ["cpu", "memory", "pids"]


def info(controllers, version="v2"):
    return json.dumps({"host": {"cgroupVersion": version, "cgroupControllers": controllers}})


class PodLimits(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        (self.base / "bin").mkdir()
        (self.base / "bin" / "podman").write_text(PODMAN)
        (self.base / "bin" / "podman").chmod(0o755)

    def run_limits(self, group="agent", controllers=ALL, version="v2", config=None):
        if config is not None:
            (self.base / "config.json").write_text(config if isinstance(config, str) else json.dumps(config))
        env = {"PATH": "%s:/usr/bin:/bin" % (self.base / "bin"), "NSIGHT_HOME": str(self.base),
               "PODMAN_INFO": info(controllers, version) if controllers is not None else ""}
        return subprocess.run([str(LIMITS), group], capture_output=True, text=True, env=env, timeout=30)

    def test_the_agents_defaults(self):
        r = self.run_limits()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.split(), ["--memory=4g", "--memory-swap=4g",
                                            "--cpus=%s" % min(4, os.cpu_count()), "--pids-limit=2048"])
        self.assertEqual(r.stderr, "")

    def test_the_proxys_limits(self):
        r = self.run_limits("proxy")
        self.assertEqual(r.stdout.split(), ["--memory=512m", "--memory-swap=512m", "--cpus=1",
                                            "--pids-limit=256"])

    def test_the_operators_config_overrides_and_none_removes(self):
        r = self.run_limits(config={"agent": {"memory": "8G", "cpus": 0.5, "pids": "none"}})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.split(), ["--memory=8g", "--memory-swap=8g", "--cpus=0.5"])

    def test_the_config_does_not_change_the_proxy(self):
        r = self.run_limits("proxy", config={"agent": {"memory": "none"}})
        self.assertIn("--memory=512m", r.stdout.split())

    def test_cpus_are_at_most_the_hosts(self):
        r = self.run_limits(config={"agent": {"cpus": 100000}})
        self.assertIn("--cpus=%d" % os.cpu_count(), r.stdout.split())

    def test_a_bad_config_is_an_error_with_no_flags(self):
        for config in ("{not json", "[]", {"agent": []}, {"agent": {"disk": "1g"}},
                       {"agent": {"memory": "lots"}}, {"agent": {"memory": "0g"}},
                       {"agent": {"cpus": 0}}, {"agent": {"cpus": "2"}}, {"agent": {"pids": 1.5}},
                       {"agent": {"pids": True}}):
            r = self.run_limits(config=config)
            self.assertEqual(r.returncode, 1, config)
            self.assertEqual(r.stdout, "", config)
            self.assertIn("config.json", r.stderr, config)

    def test_a_controller_the_host_does_not_delegate_leaves_its_limit_out_with_a_warning(self):
        r = self.run_limits(controllers=["memory", "pids"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse([f for f in r.stdout.split() if f.startswith("--cpus")])
        self.assertIn("--memory=4g", r.stdout.split())
        self.assertIn("cpus limit", r.stderr)

    def test_the_proxy_leaves_its_limits_out_quietly(self):
        r = self.run_limits("proxy", controllers=[])
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))

    def test_cgroup_v1_or_no_podman_info_applies_nothing(self):
        for kw in ({"version": "v1"}, {"controllers": None}):
            r = self.run_limits(**kw)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout, "", kw)
            self.assertIn("memory, cpus, pids limits", r.stderr, kw)

    def test_an_unknown_group_is_a_usage_error(self):
        self.assertEqual(self.run_limits("review").returncode, 2)


if __name__ == "__main__":
    unittest.main()
