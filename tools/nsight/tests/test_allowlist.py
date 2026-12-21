#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""`nsight allowurl` and `nsight rejecturl` edit the global allowlist ($NSIGHT_HOME/allowlist): each host
pattern (a hostname or *.hostname) is one tinyproxy regex line. `nsight session allowurl` takes the
same patterns, checked by the same builder (nsight-provider allowlist-regex)."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.helpers import fake_programs

REPO = Path(__file__).resolve().parent.parent
NSIGHT = REPO / "bin" / "nsight"


class GlobalAllowlist(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name) / "nsight"
        self.home.mkdir()

    def nsight(self, *args):
        env = {"PATH": os.environ["PATH"], "HOME": self._tmp.name, "NSIGHT_HOME": str(self.home),
               "NSIGHT_LIBEXEC": str(REPO / "libexec")}
        return subprocess.run(["bash", str(NSIGHT), *args], capture_output=True, text=True,
                              env=env, timeout=60)

    def entries(self):
        return (self.home / "allowlist").read_text().splitlines()

    def test_an_added_pattern_is_listed_once(self):
        self.assertEqual(self.nsight("allowurl", "a.example").returncode, 0)
        self.assertEqual(self.nsight("allowurl", "a.example").returncode, 0)
        self.assertEqual(len(self.entries()), 1)

    def test_rejecting_the_only_entry_empties_the_list(self):
        self.nsight("allowurl", "a.example")
        r = self.nsight("rejecturl", "a.example")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.entries(), [])

    def test_rejecting_one_entry_keeps_the_others(self):
        self.nsight("allowurl", "a.example", "b.example")
        self.nsight("rejecturl", "a.example")
        self.assertEqual(len(self.entries()), 1)
        self.assertEqual(self.entries(), [r"^b\.example$"])

    def test_a_wildcard_allows_the_hosts_under_the_domain(self):
        self.assertEqual(self.nsight("allowurl", "*.example.com").returncode, 0)
        self.assertEqual(self.entries(), [r"^.+\.example\.com$"])

    def test_anything_but_a_host_pattern_is_refused_and_nothing_is_written(self):
        self.nsight("allowurl", "a.example")
        for bad in ("", "*", "a.example|.*", "ex(ample.com", "foo*.com", "host.example:8443",
                    "https://a.example/x", "A.example", "*.", "a b"):
            with self.subTest(pattern=bad):
                r = self.nsight("allowurl", "b.example", bad)
                self.assertEqual(r.returncode, 1)
                self.assertIn("not a host pattern", r.stderr)
                self.assertEqual(self.entries(), [r"^a\.example$"])

    def test_rejecting_a_pattern_not_listed_fails(self):
        r = self.nsight("rejecturl", "a.example")
        self.assertEqual(r.returncode, 1)
        self.assertIn("not found", r.stderr)


# A running session's proxy: `ps -q` finds it; every call is logged; `exec grep` finds no entry.
RUNNING_PROXY = """#!/bin/sh
printf '%s\\n' "$*" >> "$PODMAN_LOG"
case "$1 $3" in ps*) echo c0ffee ;; "exec grep") exit 1 ;; esac
"""


class SessionAllowlist(unittest.TestCase):
    NAME = "calm-wide-river"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.home, self.sessions, self.log = base / "nsight", base / "sessions", base / "podman.log"
        (self.sessions / self.NAME).mkdir(parents=True)
        (self.home / "sessions" / self.NAME).mkdir(parents=True)
        (self.home / "sessions" / self.NAME / "host.json").write_text("{}")
        fake_programs(base / "bin", podman=RUNNING_PROXY)
        self.env = {"PATH": "%s:%s" % (base / "bin", os.environ["PATH"]), "HOME": str(base),
                    "NSIGHT_HOME": str(self.home), "NSIGHT_SESSIONS": str(self.sessions),
                    "NSIGHT_LIBEXEC": str(REPO / "libexec"), "PODMAN_LOG": str(self.log)}

    def nsight(self, *args):
        return subprocess.run(["bash", str(NSIGHT), "session", *args], capture_output=True,
                              text=True, env=self.env, timeout=60)

    def execs(self):
        return [l for l in self.log.read_text().splitlines() if l.startswith("exec ")]

    def test_a_bad_pattern_changes_nothing_in_the_running_proxy(self):
        r = self.nsight("allowurl", self.NAME, "a.example", "a.example|.*")
        self.assertEqual(r.returncode, 1)
        self.assertIn("not a host pattern", r.stderr)
        self.assertEqual(self.execs(), [])

    def test_a_host_pattern_is_added_as_its_regex_and_the_proxy_rereads(self):
        r = self.nsight("allowurl", self.NAME, "*.a.example")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(r"^.+\.a\.example$", self.execs()[1])
        self.assertIn("kill -HUP", self.execs()[-1])

    def test_a_failed_edit_in_the_proxy_says_so_in_one_line_and_is_not_reported_removed(self):
        (Path(self._tmp.name) / "bin" / "podman").write_text(RUNNING_PROXY.replace(
            '"exec grep") exit 1', '"exec grep") exit 0 ;; "exec sh") exit 1'))
        r = self.nsight("rejecturl", self.NAME, "a.example")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stderr.strip(),
                         "nsight: could not remove 'a.example' from allowlist for session '%s'; "
                         "it is still there" % self.NAME)
        self.assertNotIn("removed", r.stdout)

    def test_a_proxy_that_cannot_reread_is_reported(self):
        (Path(self._tmp.name) / "bin" / "podman").write_text(RUNNING_PROXY + "case \"$*\" in *HUP*) exit 1 ;; esac\n")
        r = self.nsight("allowurl", self.NAME, "a.example")
        self.assertEqual(r.returncode, 1)
        self.assertIn("did not reread its allowlist", r.stderr)


if __name__ == "__main__":
    unittest.main()
