#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""What `nsight session resume` hands podman for the agent's container. Names in the agent's
clone (a skill directory under .nsight/skills) and in host.json reach that argv: none may add a
flag or a mount, and the confinement flags must stay as nsight-agent-flags gives them.
"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.helpers import configure_provider, installed_libexec
from tests.limits import run_limited

REPO = Path(__file__).resolve().parent.parent
NSIGHT = REPO / "bin" / "nsight"
NAME = "evil-evil-sess"
SLUG = "-home-nsight-user--nsight-sessions-" + NAME
MAIN_ID = "0b6e1d2c-3f4a-4b5c-8d9e-0123456789ab"

# Logs the agent container's argv NUL-separated; every other call succeeds quietly.
PODMAN = """#!/bin/bash
echo "$1 $2" >> "$ARGV_LOG.calls"
case "$1" in
  exec) echo DROP ;;  # the proxy's iptables rules, as _pod_start checks them
  info) echo '{"host": {"cgroupVersion": "v2", "cgroupControllers": ["cpu", "memory", "pids"]}}' ;;
  run) if [ "$2" = -it ]; then printf '%s\\0' "$@" > "$ARGV_LOG"; fi ;;
esac
exit 0
"""


class AgentArgv(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.home = self.base / "home"
        self.nsight_home = self.home / ".nsight"
        self.sessions = self.home / ".nsight-sessions"
        self.clone = self.sessions / NAME
        (self.nsight_home / "sessions" / NAME).mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.clone)], check=True,
                       env=dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1"))
        self.host_json = self.nsight_home / "sessions" / NAME / "host.json"
        self.host_json.write_text(json.dumps({"name": NAME, "source": "/nonexistent",
                                              "branch": "nsight/" + NAME}))
        (self.nsight_home / "sessions" / NAME / "main-agent-id").write_text(MAIN_ID + "\n")
        configure_provider(self.nsight_home)
        self.bin = self.base / "bin"
        self.bin.mkdir()
        (self.bin / "podman").write_text(PODMAN)
        (self.bin / "podman").chmod(0o755)
        self.argv_log = self.base / "argv"
        self.libexec = installed_libexec(self.base)

    def resume(self):
        projects = self.nsight_home / "projects" / SLUG
        if not projects.is_symlink():  # the main agent's transcript, as its create left it
            projects.mkdir(parents=True, exist_ok=True)
            (projects / (MAIN_ID + ".jsonl")).write_text("{}\n")
        env = {"PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "HOME": str(self.home),
               "NSIGHT_HOME": str(self.nsight_home), "NSIGHT_SESSIONS": str(self.sessions),
               "NSIGHT_LIBEXEC": str(self.libexec), "ARGV_LOG": str(self.argv_log)}
        r = run_limited(["bash", str(NSIGHT), "session", "resume", NAME], cwd=self.base, env=env,
                        timeout=90)
        argv = self.argv_log.read_bytes().split(b"\0")[:-1] if self.argv_log.exists() else []
        return r, [a.decode(errors="replace") for a in argv]

    def flags(self):
        out = subprocess.run([str(REPO / "libexec" / "nsight-agent-flags"), "container"],
                             capture_output=True, text=True, timeout=30).stdout
        return out.splitlines()

    def assert_confined(self, argv, r):
        self.assertTrue(argv, r.stderr)
        for bad in ("--privileged", "--user=0:0", "--cap-add=ALL"):
            self.assertNotIn(bad, argv)
        flags = self.flags()
        i = argv.index(flags[0])
        self.assertEqual(argv[i:i + len(flags)], flags)
        # every -v is followed by one mount spec, and nothing else starts with "-" there
        for j, a in enumerate(argv):
            if a == "-v":
                self.assertFalse(argv[j + 1].startswith("-"), argv[j + 1])

    def test_the_agent_gets_its_resource_limits_after_its_confinement_flags(self):
        r, argv = self.resume()
        self.assert_confined(argv, r)
        flags = self.flags()
        i = argv.index(flags[-1]) + 1
        self.assertEqual(argv[i:i + 4], ["--memory=4g", "--memory-swap=4g",
                                         "--cpus=%s" % min(4, os.cpu_count()), "--pids-limit=2048"])

    def test_the_operators_config_sets_the_agents_limits(self):
        (self.nsight_home / "config.json").write_text(json.dumps(
            {"agent": {"memory": "6g", "cpus": "none", "pids": 512}}))
        r, argv = self.resume()
        self.assert_confined(argv, r)
        self.assertIn("--memory=6g", argv)
        self.assertIn("--pids-limit=512", argv)
        self.assertFalse([a for a in argv if a.startswith("--cpus")], argv)

    def test_a_skill_name_with_newlines_and_flags(self):
        (self.clone / ".nsight" / "skills" / "good").mkdir(parents=True)
        (self.clone / ".nsight" / "skills" / "a\n--user=0:0\n--privileged\n--cap-add=ALL\n--label=z").mkdir()
        r, argv = self.resume()
        self.assert_confined(argv, r)
        self.assertTrue([a for a in argv if a.endswith("/.claude/skills/good:rw")], argv)

    def test_a_skill_name_with_a_colon_or_a_leading_dash(self):
        for odd in ("x:/etc:rw", "-privileged", "a,b"):
            (self.clone / ".nsight" / "skills" / odd).mkdir(parents=True, exist_ok=True)
        r, argv = self.resume()
        self.assert_confined(argv, r)
        for a in argv:
            self.assertNotIn("/etc:rw", a)
            self.assertNotIn("-privileged:", a)
            self.assertNotIn("skills/a,b", a)

    def test_only_this_sessions_transcripts_are_mounted(self):
        other = self.nsight_home / "projects" / "-home-nsight-user--nsight-sessions-other-sess"
        other.mkdir(parents=True)
        r, argv = self.resume()
        self.assert_confined(argv, r)
        slug = "-home-nsight-user--nsight-sessions-" + NAME
        mounts = [argv[j + 1] for j, a in enumerate(argv) if a == "-v"]
        self.assertIn("%s/projects/%s:/home/nsight-user/.claude/projects/%s:rw"
                      % (self.nsight_home, slug, slug), mounts)
        self.assertFalse([m for m in mounts if m.startswith(str(self.nsight_home / "projects") + ":")])
        self.assertEqual(os.stat(self.nsight_home / "projects" / slug).st_mode & 0o777, 0o700)

    def test_a_symlinked_transcript_dir_is_refused(self):
        slug = "-home-nsight-user--nsight-sessions-" + NAME
        (self.nsight_home / "projects").mkdir(parents=True)
        (self.nsight_home / "projects" / slug).symlink_to(self.home)
        r, argv = self.resume()
        self.assertEqual(argv, [])
        self.assertIn("symlink", r.stderr)
        calls = Path(str(self.argv_log) + ".calls")
        self.assertNotIn("pod create", calls.read_text() if calls.exists() else "")

    def test_host_mounts_are_rechecked_at_launch(self):
        data = self.base / "datasets"
        data.mkdir()
        link = self.base / "link-to-home"
        link.symlink_to(self.home)
        rec = json.loads(self.host_json.read_text())
        rec["mounts"] = [{"host": str(data), "container": "/data"},
                         {"host": str(link), "container": "/h"},
                         {"host": str(self.nsight_home), "container": "/c"},
                         {"host": "/", "container": "/r"},
                         {"host": str(self.base), "container": "/b"}]  # an ancestor of NSIGHT_HOME
        self.host_json.write_text(json.dumps(rec))
        r, argv = self.resume()
        self.assert_confined(argv, r)
        mounts = [argv[j + 1] for j, a in enumerate(argv) if a == "-v"]
        self.assertIn("%s:/data:ro" % data, mounts)
        for c in ("/h", "/c", "/r", "/b"):
            self.assertFalse([m for m in mounts if m.endswith(":%s:ro" % c)], mounts)
        self.assertIn("not mounted", r.stderr)


if __name__ == "__main__":
    unittest.main()
