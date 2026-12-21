#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""libexec/nsight-integrations: the registry for shell callers (bin/nsight, the session scripts, the
completions). One line per fact, tab separated, nothing printed for what is not there.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / "libexec" / "nsight-integrations"

DEMO = """
name = "demo"
description = "Demo substrate jobs"
[host]
session = "host/session"
check_gpu = "host/check-gpu"
[configure]
command = "demo"
handler = "host/configure"
flags = ["--host", "--no-check"]
[broker]
state = "demo/sessions"
share = "whole"
[substrate]
kind = "demo"
"""


class Cli(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        d = self.root / "demo"
        (d / "host").mkdir(parents=True)
        (d / "integration.toml").write_text(DEMO)
        for name in ("session", "configure", "check-gpu"):
            (d / "host" / name).write_text("#!/bin/sh\n")
            (d / "host" / name).chmod(0o755)
        bad = self.root / "bad"
        bad.mkdir()
        (bad / "integration.toml").write_text("not = = toml")

    def run_tool(self, *args, home=None):
        env = dict(os.environ, **({"NSIGHT_HOME": str(home)} if home else {}))
        p = subprocess.run([sys.executable, str(TOOL), "--root", str(self.root), *args],
                           capture_output=True, text=True, timeout=30, env=env)
        return p.returncode, p.stdout, p.stderr

    def integration(self, name, marker=None, status=None):
        """An integration that names a setup marker and/or a status executable (which prints
        the given state)."""
        d = self.root / name
        (d / "host").mkdir(parents=True)
        toml = 'name = "%s"\ndescription = "x"\n' % name
        if marker:
            toml += ('[configure]\ncommand = "%s"\nhandler = "host/configure"\nconfigured = "%s"\n'
                     % (name, marker))
            (d / "host" / "configure").write_text("#!/bin/sh\n")
            (d / "host" / "configure").chmod(0o755)
        if status:
            toml += '[status]\nrun = "host/status"\n'
            (d / "host" / "status").write_text(
                "#!/bin/sh\necho '{\"state\": \"%s\", \"summary\": \"s\"}'\n" % status)
            (d / "host" / "status").chmod(0o755)
        (d / "integration.toml").write_text(toml)

    def test_sessions_lists_each_helper_with_its_integration(self):
        rc, out, err = self.run_tool("sessions")
        self.assertEqual((rc, out), (0, "demo\t%s\n" % (self.root / "demo" / "host" / "session")))

    def test_set_up_is_decided_by_the_marker_where_there_is_one_else_by_the_status(self):
        home = self.root / "home"
        (home / "credentials" / "marked").mkdir(parents=True)
        (home / "credentials" / "marked" / "m.json").write_text("{}")
        self.integration("marked", marker="credentials/marked/m.json", status="unset")  # file wins
        self.integration("unmarked", marker="credentials/unmarked/m.json", status="ok")  # no file: not set up
        self.integration("hardware", status="ok")             # no marker: the status decides
        self.integration("nohardware", status="unavailable")
        self.integration("neither")                           # nothing says: not listed
        rc, out, err = self.run_tool("set-up", home=home)
        self.assertEqual(rc, 0, err)
        lines = [l for l in out.splitlines() if l.split("\t")[0] in
                 ("marked", "unmarked", "hardware", "nohardware", "neither")]
        self.assertEqual(sorted(lines), ["hardware\ttrue", "marked\ttrue", "nohardware\tfalse",
                                        "unmarked\tfalse"])

    def test_share_dirs_lists_what_session_share_takes_from_the_clone(self):
        d = self.root / "svc"
        (d / "host").mkdir(parents=True)
        (d / "integration.toml").write_text(
            'name = "svc"\ndescription = "a service"\n[host]\nshare_dirs = ["svc", "more"]\n')
        self.assertEqual(self.run_tool("share-dirs")[:2], (0, "svc\nmore\n"))

    def test_commands_and_kinds_are_words_on_one_line(self):
        self.assertEqual(self.run_tool("commands")[:2], (0, "demo\n"))
        self.assertEqual(self.run_tool("kinds")[:2], (0, "demo\n"))

    def test_flags_are_the_options_a_configure_command_takes(self):
        self.assertEqual(self.run_tool("flags", "demo")[:2], (0, "--host --no-check\n"))
        self.assertEqual(self.run_tool("flags", "claude")[:2], (1, ""))

    def test_state_lists_each_substrates_per_session_state(self):
        self.assertEqual(self.run_tool("state")[:2], (0, "demo\tdemo/sessions\twhole\t\n"))

    def test_check_gpu_prints_the_handler_of_a_kind_or_fails_quietly(self):
        rc, out, _ = self.run_tool("check-gpu", "demo")
        self.assertEqual((rc, out), (0, "%s\n" % (self.root / "demo" / "host" / "check-gpu")))
        self.assertEqual(self.run_tool("check-gpu", "local")[:2], (1, ""))

    def test_a_broken_integration_is_reported_on_stderr_and_does_not_stop_the_rest(self):
        rc, out, err = self.run_tool("kinds")
        self.assertEqual((rc, out), (0, "demo\n"))
        self.assertIn("bad:", err)

    def test_no_roots_and_no_integrations_print_nothing(self):
        empty = tempfile.mkdtemp(dir=self.root)
        p = subprocess.run([sys.executable, str(TOOL), "--root", empty, "sessions"],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))

    def test_an_unknown_command_is_a_usage_error(self):
        rc, _, err = self.run_tool("frobnicate")
        self.assertEqual(rc, 2)
        self.assertIn("Usage: nsight-integrations", err)


if __name__ == "__main__":
    unittest.main()
