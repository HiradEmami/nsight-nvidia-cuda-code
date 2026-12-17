#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for `nsight session rm` (bin/nsight + libexec/nsight-session-rm): a running session needs
--force, nothing stops before the operator confirms, and removal takes the session's pods,
metadata and history with it.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from tests.helpers import LISTING_PODMAN, fake_programs

REPO = Path(__file__).resolve().parent.parent
NSIGHT = REPO / "bin" / "nsight"
SLUG = "-home-nsight-user--nsight-sessions-"

class SessionRm(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.home, self.sessions = base / "home", base / "sessions"
        self.bin, self.log = base / "bin", base / "podman.log"
        fake_programs(self.bin, podman=LISTING_PODMAN)
        for name in ("calm-wide-river", "brave-cold-stone"):
            self.make(name)

    def make(self, name, alias=None):
        clone = self.sessions / name
        (clone / ".nsight").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(clone)], check=True)
        (clone / ".git" / "info" / "exclude").write_text(".nsight/\n")
        host = self.home / "sessions" / name / "host.json"
        host.parent.mkdir(parents=True)
        host.write_text(json.dumps(dict({"name": name, "source": "/src/repo"},
                                        **({"alias": alias} if alias else {}))))
        (self.home / "projects" / (SLUG + name)).mkdir(parents=True)

    def gone(self, name):
        return not any(p.exists() for p in (self.sessions / name,
                                            self.home / "sessions" / name,
                                            self.home / "projects" / (SLUG + name)))

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def nsight(self, *args, running="", images="", stdin=""):
        return subprocess.run(["bash", str(NSIGHT), *args], capture_output=True, text=True,
                              input=stdin, env={
            "PATH": "%s:%s:/usr/bin:/bin" % (self.bin, Path(sys.executable).parent), "HOME": self._tmp.name,
            "NSIGHT_HOME": str(self.home), "NSIGHT_SESSIONS": str(self.sessions),
            "NSIGHT_LIBEXEC": str(REPO / "libexec"), "PODMAN_LOG": str(self.log),
            "RUNNING": running, "IMAGES": images})

    def test_removes_the_session_and_only_it(self):
        r = self.nsight("session", "rm", "calm-wide-river")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.gone("calm-wide-river"))
        self.assertFalse(self.gone("brave-cold-stone"))
        self.assertIn("pod rm nsight-calm-wide-river", self.calls())
        self.assertIn("pod rm nsight-calm-wide-river-review", self.calls())

    def test_removal_leaves_no_provider_credential_copy(self):
        d = self.home / "sessions" / "calm-wide-river"
        (d / "provider.env").write_text("ANTHROPIC_API_KEY=sk-live-0123456789\n")
        (d / "allowlist.derived").write_text("^x$\n")
        r = self.nsight("session", "rm", "calm-wide-river")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(d.exists())

    def test_a_session_whose_clone_is_gone_still_loses_its_launch_files(self):
        d = self.home / "sessions" / "calm-wide-river"
        (d / "provider.env").write_text("ANTHROPIC_BASE_URL=http://127.0.0.1:8201\n")
        (d / "routes.json").write_text("{}")
        shutil.rmtree(self.sessions / "calm-wide-river")
        r = self.nsight("session", "rm", "calm-wide-river")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(d.exists())
        self.assertIn("pod rm nsight-calm-wide-river", self.calls())

    def test_launch_files_go_even_when_the_clone_cannot_be_deleted(self):
        d = self.home / "sessions" / "calm-wide-river"
        (d / "provider.env").write_text("X=1\n")
        (d / "routes.json").write_text("{}")
        (d / "routes.review.json").write_text("{}")
        (d / "allowlist.derived").write_text("^x$\n")
        stuck = self.sessions / "calm-wide-river" / "stuck"
        stuck.mkdir()
        (stuck / "f").write_text("x")
        os.chmod(stuck, 0o500)
        self.addCleanup(os.chmod, stuck, 0o700)
        if os.access(stuck, os.W_OK):
            self.skipTest("directory permissions are not enforced (running as root?)")
        r = self.nsight("session", "rm", "--yes", "calm-wide-river")
        self.assertNotEqual(r.returncode, 0)
        for name in ("provider.env", "routes.json", "routes.review.json", "allowlist.derived"):
            self.assertFalse((d / name).exists(), name)

    def test_an_integrations_session_helper_is_stopped_then_removed_around_the_clone_deletion(self):
        roots = Path(self._tmp.name) / "integrations"
        demo = roots / "demo"
        (demo / "host").mkdir(parents=True)
        (demo / "integration.toml").write_text('name = "demo"\ndescription = "a session helper"\n'
                                               '[host]\nsession = "host/session"\n')
        (demo / "host" / "session").write_text(
            '#!/bin/sh\n[ -d "$SESS_DEST" ] && d=present || d=gone\n'
            'echo "demo $1 $2 clone-$d" >> "$PODMAN_LOG"\n')
        (demo / "host" / "session").chmod(0o755)
        env = {"PATH": "%s:%s:/usr/bin:/bin" % (self.bin, Path(sys.executable).parent),
               "HOME": self._tmp.name,
               "NSIGHT_HOME": str(self.home), "NSIGHT_SESSIONS": str(self.sessions),
               "NSIGHT_LIBEXEC": str(REPO / "libexec"), "NSIGHT_INTEGRATIONS": str(roots),
               "PODMAN_LOG": str(self.log), "RUNNING": "",
               "IMAGES": "", "SESS_DEST": str(self.sessions / "calm-wide-river")}
        r = subprocess.run(["bash", str(NSIGHT), "session", "rm", "calm-wide-river"],
                           capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        demo_calls = [c for c in self.calls() if c.startswith("demo ")]
        self.assertEqual(demo_calls, ["demo stop calm-wide-river clone-present",
                                      "demo remove calm-wide-river clone-gone"])

    def test_a_helper_that_reads_stdin_does_not_starve_the_next_one(self):
        roots = Path(self._tmp.name) / "integrations"
        for name in ("aaa", "bbb"):
            d = roots / name / "host"
            d.mkdir(parents=True)
            (roots / name / "integration.toml").write_text(
                'name = "%s"\ndescription = "a session helper"\n[host]\nsession = "host/session"\n' % name)
            body = "cat >/dev/null\n" if name == "aaa" else ""
            (d / "session").write_text('#!/bin/sh\n%secho "%s $1 $2" >> "$PODMAN_LOG"\n' % (body, name))
            (d / "session").chmod(0o755)
        env = {"PATH": "%s:%s:/usr/bin:/bin" % (self.bin, Path(sys.executable).parent), "HOME": self._tmp.name,
               "NSIGHT_HOME": str(self.home), "NSIGHT_SESSIONS": str(self.sessions),
               "NSIGHT_LIBEXEC": str(REPO / "libexec"), "NSIGHT_INTEGRATIONS": str(roots),
               "PODMAN_LOG": str(self.log), "RUNNING": "", "IMAGES": ""}
        r = subprocess.run(["bash", str(NSIGHT), "session", "rm", "calm-wide-river"],
                           capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = [c for c in self.calls() if c.startswith(("aaa ", "bbb "))]
        self.assertEqual(calls, ["aaa stop calm-wide-river", "bbb stop calm-wide-river",
                                 "aaa remove calm-wide-river", "bbb remove calm-wide-river"])

    def test_a_running_session_is_refused_without_force(self):
        r = self.nsight("session", "rm", "calm-wide-river", running="calm-wide-river")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("is running", r.stderr)
        self.assertFalse(self.gone("calm-wide-river"))
        self.assertFalse([c for c in self.calls() if c.startswith("pod ")])

    def test_force_stops_the_pod_then_removes(self):
        # A running clone is not inspected for uncommitted changes (its agent can still write
        # it): removal asks.
        r = self.nsight("session", "rm", "--force", "calm-wide-river", running="calm-wide-river",
                     stdin="y\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("is running", r.stdout)
        self.assertTrue(self.gone("calm-wide-river"))
        self.assertIn("pod stop nsight-calm-wide-river", self.calls())

    def test_force_yes_removes_a_running_session_without_asking(self):
        (self.sessions / "calm-wide-river" / "wip.c").write_text("x")
        # git is never run on a clone it removes without asking (nor on a running one).
        gitlog = Path(self._tmp.name) / "git.log"
        fake_programs(self.bin, git='#!/bin/sh\necho "$*" >> "%s"\nexit 1\n' % gitlog)
        r = self.nsight("session", "rm", "--force", "--yes", "calm-wide-river",
                     running="calm-wide-river")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("Remove anyway", r.stderr)
        self.assertTrue(self.gone("calm-wide-river"))
        r = self.nsight("session", "rm", "--yes", "brave-cold-stone")  # --yes alone too
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.gone("brave-cold-stone"))
        self.assertFalse(gitlog.exists(), gitlog.read_text() if gitlog.exists() else "")
        self.make("old-quiet-moon")
        old = time.time() - 7200
        os.utime(self.sessions / "old-quiet-moon", (old, old))
        # control: the shim is reached (the preview checks the clone for uncommitted changes)
        r = self.nsight("session", "rm", "--older-than", "1h", stdin="n\n")
        self.assertIn("[uncommitted changes not checked]", r.stdout)
        self.assertTrue(gitlog.exists())

    def test_another_sessions_agent_is_not_this_one(self):
        r = self.nsight("session", "rm", "wide-river", running="calm-wide-river")
        self.assertIn("not found", r.stderr)
        self.make("cold-stone")
        r = self.nsight("session", "rm", "cold-stone", running="brave-cold-stone")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_declining_leaves_a_dirty_session_untouched(self):
        (self.sessions / "calm-wide-river" / "wip.c").write_text("x")
        r = self.nsight("session", "rm", "calm-wide-river", stdin="n\n")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Aborted", r.stderr)
        self.assertFalse(self.gone("calm-wide-river"))
        self.assertFalse([c for c in self.calls() if c.startswith("pod ")])

    def test_removes_the_host_copy_of_the_environment_record(self):
        env = self.home / "sessions" / "calm-wide-river" / "environment.json"
        env.write_text("{}")
        r = self.nsight("session", "rm", "calm-wide-river")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(env.exists())
        self.assertTrue(self.gone("calm-wide-river"))

    def test_names_the_work_an_integration_reports_as_still_going(self):
        roots = Path(self._tmp.name) / "integrations"
        demo = roots / "demo"
        (demo / "agent").mkdir(parents=True)
        (demo / "integration.toml").write_text('name = "demo"\ndescription = "reports live work"\n'
                                               '[agent]\nsession_view = "agent/session_view.py"\n')
        (demo / "agent" / "session_view.py").write_text(
            "def live_work(view):\n"
            "    return ['demo job %s is still going' % n for n in view.list_dir('demo')]\n")
        (self.sessions / "calm-wide-river" / ".nsight" / "demo" / "j7").mkdir(parents=True)
        env = {"PATH": "%s:%s:/usr/bin:/bin" % (self.bin, Path(sys.executable).parent),
               "HOME": self._tmp.name, "NSIGHT_HOME": str(self.home), "NSIGHT_SESSIONS": str(self.sessions),
               "NSIGHT_LIBEXEC": str(REPO / "libexec"), "NSIGHT_INTEGRATIONS": str(roots),
               "PODMAN_LOG": str(self.log), "RUNNING": "", "IMAGES": ""}
        r = subprocess.run(["bash", str(NSIGHT), "session", "rm", "calm-wide-river"],
                           capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("demo job j7 is still going", r.stdout)

    def test_older_than_previews_aliases_and_takes_no_force(self):
        self.make("old-quiet-moon", alias="my-sweep-test")
        old = time.time() - 30 * 86400
        os.utime(self.sessions / "old-quiet-moon", (old, old))
        r = self.nsight("session", "rm", "--older-than", "2w", stdin="n\n")
        self.assertIn("old-quiet-moon", r.stdout)
        self.assertIn("(my-sweep-test)", r.stdout)
        self.assertNotIn("calm-wide-river", r.stdout)
        self.assertFalse(self.gone("old-quiet-moon"))
        r = self.nsight("session", "rm", "--force", "--older-than", "2w")
        self.assertEqual(r.returncode, 2)
        self.assertIn("--force takes session names", r.stderr)

    def test_older_than_with_no_sessions_directory_is_nothing_to_remove(self):
        shutil.rmtree(self.sessions)
        shutil.rmtree(self.home / "sessions")
        r = self.nsight("session", "rm", "--older-than", "2w")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("no removable sessions", r.stdout)


    def _clone_of_an_old_repo(self, name, created, work=None):
        """A session cloned from a repository last committed in 2025, created at `created`
        (epoch seconds), with one commit of its own at `work` when given."""
        self.make(name)
        clone = self.sessions / name
        stamps = [("base", "2025-01-01T00:00:00Z")]
        if work is not None:
            stamps.append(("work", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(work))))
        for msg, stamp in stamps:
            subprocess.run(["git", "-C", str(clone), "-c", "user.name=t", "-c",
                            "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", msg],
                           check=True, env={**os.environ, "GIT_COMMITTER_DATE": stamp,
                                            "GIT_AUTHOR_DATE": stamp})
        base = subprocess.run(["git", "-C", str(clone), "rev-list", "--max-parents=0", "HEAD"],
                              check=True, capture_output=True, text=True).stdout.strip()
        host = self.home / "sessions" / name / "host.json"
        host.write_text(json.dumps({"name": name, "source": "/src/repo", "base": base,
                                    "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(created))}))

    def test_older_than_reckons_the_sessions_own_activity_not_its_sources_commits(self):
        now = time.time()
        self._clone_of_an_old_repo("fresh-old-repo", created=now - 600)
        self._clone_of_an_old_repo("idle-old-repo", created=now - 40 * 86400)
        self._clone_of_an_old_repo("busy-old-repo", created=now - 40 * 86400, work=now - 86400)
        self._clone_of_an_old_repo("talky-old-repo", created=now - 40 * 86400)
        (self.home / "projects" / (SLUG + "talky-old-repo") / "0.jsonl").write_text("{}\n")
        for name in ("calm-wide-river", "brave-cold-stone"):
            os.utime(self.sessions / name, (now, now))
        r = self.nsight("session", "rm", "--older-than", "2w", stdin="n\n")
        self.assertIn("idle-old-repo", r.stdout)
        self.assertRegex(r.stdout, r"idle-old-repo .* last active 40d ago")
        for name in ("fresh-old-repo", "busy-old-repo", "talky-old-repo"):
            with self.subTest(name=name):
                self.assertNotIn(name, r.stdout)
        self.assertFalse(self.gone("idle-old-repo"))


if __name__ == "__main__":
    unittest.main()
