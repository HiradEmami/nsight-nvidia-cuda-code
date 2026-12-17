#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for session aliases in bin/nsight: `nsight session alias`, `create --alias`, and every
<name> argument taking a session's alias. A session's name never changes; its alias is a
second name in its host.json ($NSIGHT_HOME/sessions/<name>/host.json).
"""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
NSIGHT = REPO / "bin" / "nsight"


class SessionAlias(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.home, self.sessions = base / "home", base / "sessions"
        # No pods here: a podman that finds none.
        self.bin = base / "bin"
        self.bin.mkdir()
        (self.bin / "podman").write_text("#!/bin/sh\nexit 1\n")
        (self.bin / "podman").chmod(0o755)
        for name in ("calm-wide-river", "brave-cold-stone"):
            (self.sessions / name / ".nsight").mkdir(parents=True)
            self.host(name).parent.mkdir(parents=True)
            self.host(name).write_text(json.dumps(
                {"name": name, "source": "/src/repo", "branch": "nsight/" + name,
                 "created": "2026-11-05T00:00:00Z"}))

    def host(self, name):
        return self.home / "sessions" / name / "host.json"

    def meta(self, name):
        return json.loads(self.host(name).read_text())

    def nsight(self, *args):
        return subprocess.run(["bash", str(NSIGHT), *args], capture_output=True, text=True, env={
            "PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": self._tmp.name,
            "NSIGHT_HOME": str(self.home), "NSIGHT_SESSIONS": str(self.sessions),
            "NSIGHT_LIBEXEC": str(REPO / "libexec")})

    def test_a_name_that_is_not_a_session_name_is_refused_before_it_is_used(self):
        """Its directory and host record exist (a `..` path reaches a real one), so only the
        name rule refuses it."""
        (self.sessions / "Odd.Name" / ".nsight").mkdir(parents=True)
        self.host("Odd.Name").parent.mkdir(parents=True)
        self.host("Odd.Name").write_text(json.dumps({"name": "Odd.Name"}))
        for name in ("Odd.Name", "../sessions/calm-wide-river"):
            for verb in (("summary", name), ("alias", name, "some-alias"), ("resume", name)):
                with self.subTest(verb=verb):
                    r = self.nsight("session", *verb)
                    self.assertNotEqual(r.returncode, 0)
                    self.assertIn("invalid session name", r.stderr)

    def test_alias_is_recorded_and_listed(self):
        r = self.nsight("session", "alias", "calm-wide-river", "my-sweep-test")
        self.assertEqual(r.returncode, 0, r.stderr)
        meta = self.meta("calm-wide-river")
        self.assertEqual(meta["alias"], "my-sweep-test")
        self.assertEqual(meta["branch"], "nsight/calm-wide-river")
        self.assertIn("alias my-sweep-test", " ".join(self.nsight("session", "ls").stdout.split()))

    def test_setting_it_again_replaces_it_and_clear_removes_it(self):
        self.nsight("session", "alias", "calm-wide-river", "first-name")
        r = self.nsight("session", "alias", "first-name", "second-name")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.meta("calm-wide-river")["alias"], "second-name")
        r = self.nsight("session", "alias", "second-name", "--clear")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("alias", self.meta("calm-wide-river"))

    def test_names_and_aliases_share_one_namespace(self):
        self.nsight("session", "alias", "calm-wide-river", "my-sweep-test")
        r = self.nsight("session", "alias", "brave-cold-stone", "my-sweep-test")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("already the alias of session 'calm-wide-river'", r.stderr)
        r = self.nsight("session", "alias", "brave-cold-stone", "calm-wide-river")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("already a session's name", r.stderr)
        self.assertNotIn("alias", self.meta("brave-cold-stone"))
        # A session may set the alias it already has.
        r = self.nsight("session", "alias", "calm-wide-river", "my-sweep-test")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_an_alias_follows_the_name_rules(self):
        for bad in ("Sweep", "sweep test", "9sweep", "ab", "a/b", "-x"):
            r = self.nsight("session", "alias", "calm-wide-river", bad)
            self.assertNotEqual(r.returncode, 0, bad)
        self.assertNotIn("alias", self.meta("calm-wide-river"))

    def test_an_unknown_session_is_not_found(self):
        r = self.nsight("session", "alias", "no-such-session", "my-sweep-test")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("session 'no-such-session' not found", r.stderr)

    def test_a_verb_takes_the_alias(self):
        self.nsight("session", "alias", "calm-wide-river", "my-sweep-test")
        asset = Path(self._tmp.name) / "vectors.bin"
        asset.write_text("x")
        r = self.nsight("session", "inject", "my-sweep-test", str(asset))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.sessions / "calm-wide-river" / "vectors.bin").exists())

    def test_rm_by_alias_removes_the_session_and_its_alias(self):
        self.nsight("session", "alias", "calm-wide-river", "my-sweep-test")
        r = self.nsight("session", "rm", "my-sweep-test")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((self.sessions / "calm-wide-river").exists())
        self.assertFalse(self.host("calm-wide-river").exists())
        self.assertTrue((self.sessions / "brave-cold-stone").exists())

    def test_create_refuses_a_taken_alias_before_anything_else(self):
        self.nsight("session", "alias", "calm-wide-river", "my-sweep-test")
        for alias, why in (("my-sweep-test", "already the alias"),
                           ("brave-cold-stone", "already a session's name"),
                           ("Bad Alias", "invalid alias")):
            r = self.nsight("session", "create", self._tmp.name, "--alias", alias,
                         "--environment", "x")
            self.assertNotEqual(r.returncode, 0)
            self.assertIn(why, r.stderr)
        self.assertEqual(sorted(p.name for p in self.sessions.iterdir()),
                         ["brave-cold-stone", "calm-wide-river"])


if __name__ == "__main__":
    unittest.main()
