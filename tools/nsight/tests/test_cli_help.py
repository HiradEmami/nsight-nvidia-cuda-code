#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""`nsight help` is complete: every verb bin/nsight dispatches, every flag a verb parses and every verb
`nsight session config` takes from its helper is in the help, and the cost budget's meters are named.
The expected sets come from the code, so a verb or flag added without its help line fails here.

Stdlib only:  python3 -m unittest tests.test_cli_help -v
"""
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
NSIGHT = REPO / "bin" / "nsight"
SRC = NSIGHT.read_text()


def function_body(name):
    m = re.search(r"^%s\(\) \{\n(.*?)^\}\n" % re.escape(name), SRC, re.S | re.M)
    assert m, name
    return m.group(1)


def case_labels(body):
    """The words each `case` arm of BODY matches, not `*`: a verb or a flag."""
    out = set()
    for arm in re.findall(r"^\s*((?:[-A-Za-z0-9_]+\|?)+)\)", body, re.M):
        out.update(w for w in arm.split("|") if w)
    return out


def long_flags(body):
    return {w for w in case_labels(body) if w.startswith("--") and w != "--help"}


class Help(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = tempfile.TemporaryDirectory()
        cls.env = {**os.environ, "HOME": cls.home.name, "NSIGHT_HOME": cls.home.name + "/nsight"}

    @classmethod
    def tearDownClass(cls):
        cls.home.cleanup()

    def nsight(self, *args):
        return subprocess.run([str(NSIGHT), *args], env=self.env, capture_output=True, text=True, timeout=60)

    def entry(self, *words):
        r = self.nsight(*words, "--help")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith("Usage:\n"), r.stdout)
        return r.stdout

    def test_every_session_and_skill_verb_has_an_entry(self):
        for command, fn in (("session", "cmd_session"), ("skill", "cmd_skill")):
            verbs = {v for v in case_labels(function_body(fn)) if re.fullmatch(r"[a-z]+", v)}
            self.assertTrue(verbs, command)
            for verb in sorted(verbs):
                with self.subTest(command=command, verb=verb):
                    self.assertIn("nsight %s %s" % (command, verb), self.entry(command, verb))

    def test_every_flag_a_verb_parses_is_in_its_entry(self):
        for fn, words in (("cmd_session_create", ("session", "create")),
                          ("cmd_session_resume", ("session", "resume")),
                          ("cmd_session_rm", ("session", "rm"))):
            flags = long_flags(function_body(fn))
            self.assertTrue(flags, fn)
            entry = self.entry(*words)
            for flag in sorted(flags):
                with self.subTest(verb=" ".join(words), flag=flag):
                    self.assertIn(flag, entry)

    def test_session_config_names_every_verb_its_helper_takes(self):
        helper = (REPO / "agent" / "hooks" / "nsight-session-config").read_text()
        verbs = set(re.findall(r"^  nsight-session-config ([a-z]+)\b", helper, re.M)) - {"spec"}
        self.assertEqual(verbs, {"show", "get", "set", "add", "unset", "check", "fields", "meters"})
        entry = self.entry("session", "config")
        for verb in sorted(verbs):
            with self.subTest(verb=verb):
                self.assertRegex(entry, r"nsight session config <name> \[?%s\b" % verb)

    def test_completions_offer_every_session_config_verb(self):
        verbs = "show get set add unset check fields meters".split()
        m = re.search(r'compgen -W "(show [a-z ]+)" -- "\$cur"', (REPO / "completions" / "nsight.bash").read_text())
        self.assertIsNotNone(m)
        self.assertEqual(sorted(m.group(1).split()), sorted(verbs))

    def test_the_cost_budget_names_its_meters_and_where_to_list_them(self):
        entry = self.entry("session", "create")
        budget = " ".join(entry[entry.index("--cost-budget <meter>=<usd>:"):].split())  # as read, not as wrapped
        self.assertIn("`inference`", budget)
        self.assertIn("nsight session config <name> meters", budget)
        self.assertIn("soft", budget)

    def test_configure_says_how_to_reach_the_integrations(self):
        entry = self.entry("configure")
        self.assertIn("nsight configure help", entry)
        self.assertIn("integration", entry)

    def test_help_for_a_configure_command_is_the_commands_own(self):
        env = {**self.env, "NSIGHT_LIBEXEC": str(REPO / "libexec")}
        run = lambda *a: subprocess.run([str(NSIGHT), *a], env=env, capture_output=True, text=True,
                                        stdin=subprocess.DEVNULL, timeout=60)
        own = run("configure", "claude", "--help")
        self.assertEqual(own.returncode, 0, own.stderr)
        self.assertIn("usage: nsight configure claude", own.stdout)
        via_help = run("help", "configure", "claude")
        self.assertEqual((via_help.returncode, via_help.stdout), (0, own.stdout), via_help.stderr)

    def test_the_help_does_not_call_a_budget_a_cap(self):
        text = self.nsight("help").stdout
        self.assertTrue(text.startswith("Usage:"))
        self.assertNotRegex(text, r"(?i)\bcaps?\b")


if __name__ == "__main__":
    unittest.main()
