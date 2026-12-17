#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The agent container must not carry the privileges that defeat the egress boundary.

The proxy's iptables rule accepts any packet from the tinyproxy uid. An agent that can
setuid() to that uid reaches the internet directly, skipping the allowlist (shown by
harness/egress-uid-test.sh). The agent therefore runs with no capabilities, default
seccomp and no-new-privileges, as a non-root user. tests/test_launcher holds that every
`podman run` of the agent (session and review) carries these flags.
"""
import re
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FLAGS = REPO / "libexec" / "nsight-agent-flags"

# Nothing the agent container is launched with may grant these back.
FORBIDDEN = ("CAP_SYS_ADMIN", "CAP_SETUID", "CAP_SETGID", "CAP_NET_ADMIN", "seccomp=unconfined",
             "--privileged", "/dev/fuse", "--cap-add")


def flags(group="container"):
    out = subprocess.run([str(FLAGS), group], capture_output=True, text=True, check=True).stdout
    return out.split()


class AgentFlags(unittest.TestCase):
    def test_drops_every_capability(self):
        self.assertIn("--cap-drop=ALL", flags())

    def test_blocks_privilege_gain(self):
        self.assertIn("--security-opt=no-new-privileges", flags())

    def test_runs_as_a_non_root_user(self):
        user = [f for f in flags() if f.startswith("--user=")]
        self.assertEqual(len(user), 1, "exactly one --user flag")
        self.assertNotRegex(user[0], r"^--user=(0|root)(:|$)")

    def test_maps_the_operator_onto_that_user(self):
        # The clone and history mounts belong to the operator; without keep-id the agent
        # (uid != container root) could not write them. Rootless podman takes --userns on
        # the pod, not on a container joining one.
        self.assertTrue(any(f.startswith("--userns=keep-id") for f in flags("pod")))
        self.assertFalse(any(f.startswith("--userns") for f in flags("container")))

    def test_the_user_namespace_maps_the_same_uid_the_agent_runs_as(self):
        uid = re.search(r"--user=(\d+)", " ".join(flags())).group(1)
        userns = [f for f in flags("pod") if f.startswith("--userns=keep-id")][0]
        self.assertIn("uid=%s" % uid, userns)

    def test_unknown_group_is_an_error(self):
        r = subprocess.run([str(FLAGS), "nope"], capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)

    def test_grants_nothing_back(self):
        joined = " ".join(flags() + flags("pod"))
        for bad in FORBIDDEN:
            self.assertNotIn(bad, joined)


if __name__ == "__main__":
    unittest.main()
