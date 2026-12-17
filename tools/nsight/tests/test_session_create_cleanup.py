#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""`nsight session create` that stops before its agent container starts leaves nothing behind: no
session listed, no pod. One whose agent started is a session even if the agent exits. podman is a
stub that fails the step FAIL_AT names and says whether the agent container ever started.
"""
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import (configure_provider, fake_programs, installed_libexec, load_script,
                           logging_podman)

REPO = Path(__file__).resolve().parent.parent
NSIGHT = REPO / "bin" / "nsight"

# FAIL_AT: the start of the podman command line that fails, with FAIL_RC (126 by default, as
# podman exits when it cannot start a container). STARTED: what `inspect {{.State.StartedAt.IsZero}}` answers false to.
PODMAN = logging_podman("""[ -n "$FAIL_AT" ] && case "$*" in "$FAIL_AT"*) echo "Error: could not find slirp4netns" >&2; exit "${FAIL_RC:-126}" ;; esac
case "$1" in
exec) echo DROP; exit 0 ;;
inspect) case "$*" in
    *StartedAt.IsZero*) [ -n "$STARTED" ] && echo false || echo true ;;
    *State.Running*) echo false ;;
    esac ;;
ps) exit 0 ;;
esac
""")


class CreateCleanup(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = self.base = Path(self._tmp.name).resolve()
        self.home, self.sessions = base / "home", base / "sessions"
        self.bin, self.log = base / "bin", base / "podman.log"
        for d in (self.home, self.sessions):
            d.mkdir()
        fake_programs(self.bin, podman=PODMAN, clear="#!/bin/sh\n", tput="#!/bin/sh\n")
        configure_provider(self.home)
        self.src = base / "src"
        subprocess.run(["git", "init", "-q", str(self.src)], check=True)
        subprocess.run(["git", "-C", str(self.src), "-c", "user.email=t@example.com",
                        "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init"],
                       check=True)
        self.libexec = installed_libexec(base)

    def create(self, fail_at="", started="", *flags, fail_rc="126"):
        return subprocess.run(
            ["bash", str(NSIGHT), "session", "create", str(self.src),
             "--environment", "nvcr.io/nvidia/cuda:13", *flags],
            capture_output=True, text=True, timeout=120, env={
                "PATH": "%s:%s:/usr/bin:/bin" % (self.bin, Path(sys.executable).parent),
                "HOME": str(self.base), "TERM": "dumb", "NSIGHT_HOME": str(self.home),
                "NSIGHT_SESSIONS": str(self.sessions), "NSIGHT_LIBEXEC": str(self.libexec),
                "PODMAN_LOG": str(self.log), "FAIL_AT": fail_at, "FAIL_RC": fail_rc,
                "STARTED": started,
                "NSIGHT_HEADLESS_WAIT_S": "0"})

    def made(self):
        return (sorted(p.name for p in self.sessions.iterdir()),
                sorted(p.name for p in (self.home / "sessions").iterdir())
                if (self.home / "sessions").is_dir() else [])

    def podman_ran(self, prefix):
        return [l for l in self.log.read_text().splitlines() if l.startswith(prefix)]

    def assert_nothing_left(self, r):
        self.assertNotEqual(r.returncode, 0, r.stderr)
        self.assertIn("was not created; what was made for it is removed", r.stderr)
        self.assertEqual(self.made(), ([], []))
        self.assertTrue(self.podman_ran("pod rm"))

    def test_a_pod_podman_cannot_create_leaves_no_session(self):
        r = self.create(fail_at="pod create")
        self.assert_nothing_left(r)
        self.assertIn("could not find slirp4netns", r.stderr)

    def test_a_proxy_podman_cannot_start_leaves_no_session(self):
        self.assert_nothing_left(self.create(fail_at="run -d"))

    def test_an_agent_container_that_never_started_leaves_no_session(self):
        for fail_at, flags in (("run -it", ()), ("run -dit", ("--headless",))):
            with self.subTest(fail_at=fail_at):
                self.assert_nothing_left(self.create(fail_at, "", *flags))
                self.assertTrue(self.podman_ran(fail_at))
                self.log.unlink()

    def test_a_session_whose_agent_started_is_kept_when_the_agent_exits(self):
        r = self.create("run -it", "yes")
        self.assertNotIn("was not created", r.stderr)
        names, records = self.made()
        self.assertEqual(len(names), 1, r.stderr)
        self.assertEqual(records, names)

    def test_an_agent_that_exits_with_its_own_status_is_kept_whatever_inspect_says(self):
        r = self.create("run -it", "", fail_rc="1")
        self.assertNotIn("was not created", r.stderr)
        self.assertEqual(len(self.made()[0]), 1, r.stderr)

    def test_a_session_that_starts_is_kept(self):
        r = self.create("", "yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("was not created", r.stderr)
        self.assertEqual(len(self.made()[0]), 1)

    def test_a_create_whose_name_is_taken_leaves_the_session_that_has_it(self):
        # The race new-name cannot see: another create took the name after it answered.
        hostrec = self.libexec / "nsight-hostrec"
        hostrec.unlink()
        hostrec.write_text('#!/bin/sh\n[ "$1" = new-name ] && { echo calm-wide-river; exit 0; }\n'
                           'exec "%s" "$@"\n' % (REPO / "libexec" / "nsight-hostrec"))
        hostrec.chmod(0o755)
        (self.sessions / "calm-wide-river").mkdir()
        (self.home / "sessions" / "calm-wide-river").mkdir(parents=True)
        (self.home / "sessions" / "calm-wide-river" / "host.json").write_text("{}")
        r = self.create("", "yes")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("already exists", r.stderr)
        self.assertNotIn("was not created", r.stderr)
        self.assertEqual(self.made(), (["calm-wide-river"], ["calm-wide-river"]))
        self.assertTrue((self.home / "sessions" / "calm-wide-river" / "host.json").is_file())
        self.assertFalse(self.log.exists() and self.podman_ran("pod rm"))


class NewName(unittest.TestCase):
    """`nsight-hostrec new-name` refuses a name that has a clone, a host record or an alias."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.home, self.sessions = base / "home", base / "sessions"
        self.env = mock.patch.dict(os.environ, NSIGHT_HOME=str(self.home), NSIGHT_SESSIONS=str(self.sessions))
        self.env.start()
        self.addCleanup(self.env.stop)
        self.hostrec = load_script(REPO / "libexec" / "nsight-hostrec", "nsight_hostrec_cli")
        # Every try draws the same name: the first adjective twice and the first noun.
        first = mock.Mock(choice=lambda seq: seq[0])
        patch = mock.patch.object(self.hostrec.random, "SystemRandom", return_value=first)
        patch.start()
        self.addCleanup(patch.stop)
        self.name = "%s-%s-%s" % (self.hostrec.ADJECTIVES[0], self.hostrec.ADJECTIVES[0],
                                  self.hostrec.NOUNS[0])

    def test_a_free_name_is_printed(self):
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.hostrec.new_name()
        self.assertEqual(out.getvalue(), self.name + "\n")

    def test_a_name_with_a_clone_or_a_host_record_is_refused(self):
        for what, d in (("clone", self.sessions), ("host record", self.home / "sessions")):
            with self.subTest(what):
                (d / self.name).mkdir(parents=True)
                with self.assertRaises(self.hostrec.Refused):
                    self.hostrec.new_name()
                (d / self.name).rmdir()


if __name__ == "__main__":
    unittest.main()
