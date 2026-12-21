#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""bin/nsight's main-agent id (the conversation `nsight session resume` resumes) is host state:
$NSIGHT_HOME/sessions/<name>/main-agent-id, only ever a UUID. Create starts the main agent with a
fresh one (--session-id); nothing in the clone, which the agent writes, is ever read for it.
Resume refuses a session with no saved id or no transcript for it.
"""
import os
import tempfile
import time
import unittest
from pathlib import Path

from tests.helpers import bash_functions
from tests.limits import run_limited

REPO = Path(__file__).resolve().parent.parent
NAME = "calm-wide-river"
SLUG = "-home-nsight-user--nsight-sessions-" + NAME
UUID1 = "0b6e1d2c-3f4a-4b5c-8d9e-0123456789ab"
UUID2 = "f00dfeed-1234-4abc-9def-a0b1c2d3e4f5"


class MainAgentId(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name).resolve()
        self.home, self.sessions = base / "home", base / "sessions"
        self.state = self.sessions / NAME / ".nsight"
        self.state.mkdir(parents=True)
        (self.home / "sessions" / NAME).mkdir(parents=True)
        self.projects = self.home / "projects" / SLUG
        self.projects.mkdir(parents=True)
        self.victim = base / "bashrc"
        self.victim.write_text("# operator's\n")
        self.host_file = self.home / "sessions" / NAME / "main-agent-id"

    def transcript(self, stem, age=0):
        p = self.projects / (stem + ".jsonl")
        p.write_text("{}\n")
        t = time.time() - age
        os.utime(p, (t, t))

    def bash(self, script, fns):
        src = ("set -euo pipefail\nNSIGHT_HOME=%s\nSESSIONS_DIR=%s\nLIBEXEC_DIR=%s\n"
               'export NSIGHT_HOME NSIGHT_SESSIONS="$SESSIONS_DIR"\n'
               'die() { echo "nsight: $*" >&2; exit 1; }\n%s\n%s\n') % (
            self.home, self.sessions, REPO / "libexec", bash_functions(*fns), script)
        return run_limited(["bash", "-c", src], timeout=30)

    def helpers(self):
        return ["_main_agent_id_file", "_valid_agent_id", "_hostrec"]

    def resume(self):
        return self.bash('_resume_agent_id "%s"' % NAME, ["_resume_agent_id"] + self.helpers())

    def resume_id(self):
        r = self.resume()
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def refused(self, why):
        r = self.resume()
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "")
        self.assertIn("session '%s' cannot be resumed: " % NAME, r.stderr)
        self.assertIn(why, r.stderr)

    def test_the_saved_id_is_resumed_though_a_newer_transcript_is_there(self):
        self.host_file.write_text(UUID2 + "\n")
        self.transcript(UUID2, age=60)
        self.transcript(UUID1)
        self.assertEqual(self.resume_id(), UUID2)

    def test_no_saved_id_is_refused(self):
        self.transcript(UUID1)
        self.refused("no saved main agent id (%s)" % self.host_file)

    def test_nothing_in_the_clone_stands_in_for_the_saved_id(self):
        secret = Path(self._tmp.name) / "secret"
        secret.write_text(UUID2 + "\n")
        old = self.state / "main-agent-id"
        self.transcript(UUID2)
        for plant in ("symlink", "fifo", UUID2):
            with self.subTest(plant=plant[:12]):
                if old.exists() or old.is_symlink():
                    old.unlink()
                if plant == "symlink":
                    old.symlink_to(secret)
                elif plant == "fifo":
                    os.mkfifo(old)
                else:
                    old.write_text(plant)
                self.refused("no saved main agent id")
        self.assertEqual(self.victim.read_text(), "# operator's\n")

    def test_a_saved_id_whose_transcript_is_gone_is_refused(self):
        self.host_file.write_text(UUID2 + "\n")
        self.transcript(UUID1)
        self.refused("its main agent's transcript %s/%s.jsonl is missing" % (self.projects, UUID2))

    def test_a_transcript_that_is_a_symlink_is_refused(self):
        self.host_file.write_text(UUID2 + "\n")
        (self.projects / (UUID2 + ".jsonl")).symlink_to(self.victim)
        self.refused("is missing")

    def test_create_starts_the_main_agent_with_a_fresh_id_it_keeps(self):
        r = self.bash('id=$(_hostrec new-agent-id); _valid_agent_id "$id"; _write_main_agent_id "%s" "$id"; '
                      'echo "$id"' % NAME, ["_write_main_agent_id"] + self.helpers())
        self.assertEqual(r.returncode, 0, r.stderr)
        made = r.stdout.strip()
        self.assertEqual(self.host_file.read_text().strip(), made)
        self.transcript(made, age=60)
        self.transcript(UUID1)  # a later review's transcript is newer
        self.assertEqual(self.resume_id(), made)

    def test_only_a_uuid_reaches_resume(self):
        for saved in ("--settings={}", UUID2 + " " * 80, UUID2.upper()):
            with self.subTest(saved=saved[:12]):
                self.host_file.write_text(saved + "\n")
                self.transcript(saved.strip())
                self.refused("no saved main agent id")


if __name__ == "__main__":
    unittest.main()
