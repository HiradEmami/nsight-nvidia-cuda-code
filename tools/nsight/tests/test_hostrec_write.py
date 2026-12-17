#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Writes to a session's host record go through nsight_hostrec (`nsight-hostrec init|set|unset|
set-mounts|check-mount`): in place under a lock, each value checked by the rule load() reads it
back with, and a record that is not a JSON object refused, never rewritten.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import bash_functions

REPO = Path(__file__).resolve().parent.parent
HOSTREC = REPO / "libexec" / "nsight-hostrec"
NAME = "calm-wide-river"


class HostRecordWrites(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name).resolve()
        self.home, self.sessions = base / "home", base / "sessions"
        self.sessions.mkdir()
        self.data = base / "data"
        self.data.mkdir()
        self.record = self.home / "sessions" / NAME / "host.json"

    def hostrec(self, *args, stdin=""):
        return subprocess.run([str(HOSTREC), *args], capture_output=True, text=True, input=stdin,
                              timeout=30, env={**os.environ, "NSIGHT_HOME": str(self.home),
                                               "NSIGHT_SESSIONS": str(self.sessions)})

    def init(self, source="/src/repo"):
        r = self.hostrec("init", NAME, source, "main")
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(self.record.read_text())

    def test_init_writes_valid_json_whatever_the_source_path_holds(self):
        rec = self.init('/src/a "quoted" \\ path')
        self.assertEqual(rec["source"], '/src/a "quoted" \\ path')
        self.assertEqual((rec["branch"], rec["base"]), ("nsight/" + NAME, "main"))
        self.assertIn("created", rec)
        r = self.hostrec("init", NAME, "/src/repo", "main")
        self.assertEqual(r.returncode, 1)
        self.assertIn("already has a host record", r.stderr)

    def test_a_new_session_name_and_agent_id(self):
        sys.path.insert(0, str(REPO / "libexec"))
        import nsight_hostrec
        r = self.hostrec("new-name")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout, r"^[a-z]+-[a-z]+-[a-z]+\n$")
        self.assertTrue(nsight_hostrec.NAME_RE.fullmatch(r.stdout.strip()))
        self.assertTrue(re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\n",
                                     self.hostrec("new-agent-id").stdout))

    def test_a_write_keeps_the_file_and_every_other_field(self):
        self.init()
        inode = self.record.stat().st_ino
        self.assertEqual(self.hostrec("set", NAME, "alias", "my-sweep-test").returncode, 0)
        self.assertEqual(self.hostrec("set", NAME, "backend", "codex").returncode, 0)
        rec = json.loads(self.record.read_text())
        self.assertEqual((rec["alias"], rec["backend"], rec["source"]),
                         ("my-sweep-test", "codex", "/src/repo"))
        self.assertEqual(self.hostrec("unset", NAME, "alias").returncode, 0)
        self.assertNotIn("alias", json.loads(self.record.read_text()))
        self.assertEqual(self.record.stat().st_ino, inode)  # the agent's bind mount sees it
        self.assertTrue(self.record.read_text().endswith("}\n"))

    def test_values_are_checked_as_they_are_read_back(self):
        self.init()
        for args in (("set", NAME, "alias", "Bad Alias"), ("set", NAME, "backend", "gpt"),
                     ("set", NAME, "source", "/elsewhere")):
            with self.subTest(args=args):
                r = self.hostrec(*args)
                self.assertEqual(r.returncode, 1, r.stdout)
        self.assertNotIn("alias", json.loads(self.record.read_text()))

    def test_an_alias_another_session_has_is_refused_at_the_write(self):
        # Two creates, or a create and `nsight session alias`, both passed the early check.
        self.init()
        other = "bold-dry-oak"
        self.assertEqual(self.hostrec("init", other, "/src/repo", "main").returncode, 0)
        self.assertEqual(self.hostrec("set", other, "alias", "my-alias").returncode, 0)
        (self.sessions / "taken-name").mkdir()
        for alias, why in (("my-alias", "already the alias of session '%s'" % other),
                           ("taken-name", "already a session's name")):
            with self.subTest(alias=alias):
                r = self.hostrec("set", NAME, "alias", alias)
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn(why, r.stderr)
        self.assertNotIn("alias", json.loads(self.record.read_text()))
        # Setting a session's own alias again is no conflict.
        self.assertEqual(self.hostrec("set", other, "alias", "my-alias").returncode, 0)

    def test_a_record_that_is_not_an_object_is_refused_not_rewritten(self):
        self.init()
        self.record.write_text("{not json")
        r = self.hostrec("set", NAME, "backend", "claude")
        self.assertEqual(r.returncode, 1)
        self.assertIn("is not a JSON object", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(self.record.read_text(), "{not json")

    def test_mounts_are_checked_when_they_are_recorded(self):
        self.init()
        afile = self.data / "weights.bin"
        afile.write_text("w")
        for host in (str(afile), str(self.sessions), str(self.home)):
            with self.subTest(host=host):
                self.assertEqual(self.hostrec("check-mount", host, "/m").returncode, 1)
                self.assertEqual(self.hostrec("set-mounts", NAME, host + ":/m").returncode, 1)
        self.assertEqual(self.hostrec("check-mount", str(self.data), "/m:ro").returncode, 1)
        self.assertEqual(self.hostrec("check-mount", str(self.data), "/data").returncode, 0)
        self.assertEqual(self.hostrec("set-mounts", NAME, "%s:/data" % self.data).returncode, 0)
        self.assertEqual(json.loads(self.record.read_text())["mounts"],
                         [{"host": str(self.data), "container": "/data"}])

    def test_integrations_are_recorded_as_set_up_or_not(self):
        self.init()
        r = self.hostrec("record-integrations", NAME, stdin="alpha\ttrue\nbeta\tfalse\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(self.record.read_text())["integrations"],
                         {"alpha": True, "beta": False})

    def test_operator_email_is_recorded_with_the_integrations(self):
        self.init()
        self.hostrec("record-integrations", NAME, stdin="")
        self.assertIs(json.loads(self.record.read_text())["notify"], False)
        saved = self.home / "credentials" / "notify" / "notify.json"
        saved.parent.mkdir(parents=True)
        saved.write_text("{}")
        self.assertEqual(self.hostrec("record-integrations", NAME, stdin="").returncode, 0)
        self.assertIs(json.loads(self.record.read_text())["notify"], True)


    def resolve_mount(self, spec):
        src = ('set -euo pipefail\nNSIGHT_HOME=%s\nSESSIONS_DIR=%s\nLIBEXEC_DIR=%s\n'
               'export NSIGHT_HOME NSIGHT_SESSIONS="$SESSIONS_DIR"\n'
               'die() { echo "nsight: $*" >&2; exit 1; }\n%s\n_resolve_mount "%s"\n'
               % (self.home, self.sessions, REPO / "libexec",
                  bash_functions("_hostrec", "_resolve_mount"), spec))
        return subprocess.run(["bash", "-c", src], capture_output=True, text=True, timeout=30)

    def test_create_refuses_a_mount_every_launch_would_drop(self):
        afile = self.data / "weights.bin"
        afile.write_text("w")
        for spec in (str(afile), str(self.sessions), "%s:/m:ro" % self.data):
            with self.subTest(spec=spec):
                r = self.resolve_mount(spec)
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn("--mount", r.stderr)
        r = self.resolve_mount("%s:/data" % self.data)
        self.assertEqual((r.returncode, r.stdout), (0, "%s:/data\n" % self.data), r.stderr)


if __name__ == "__main__":
    unittest.main()
