#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""`nsight skill install|list|rm` manage the operator's skills in $NSIGHT_HOME/skills/<name>/."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
NSIGHT = REPO / "bin" / "nsight"


class Skills(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.home = self.tmp / "nsight"
        self.skills = self.home / "skills"
        self.src = self.tmp / "src" / "my-skill"
        self.src.mkdir(parents=True)
        (self.src / "SKILL.md").write_text("---\ndescription: does a thing\n---\n")
        (self.src / ".venv").mkdir()

    def nsight(self, *args):
        env = {"PATH": os.environ["PATH"], "HOME": str(self.tmp), "NSIGHT_HOME": str(self.home),
               "NSIGHT_LIBEXEC": str(REPO / "libexec")}
        return subprocess.run(["bash", str(NSIGHT), "skill", *args], capture_output=True,
                              text=True, env=env, timeout=60)

    def install_keeper(self):
        keep = self.skills / "keepme"
        keep.mkdir(parents=True)
        (keep / "SKILL.md").write_text("keep\n")
        return keep

    def test_install_copies_the_source_under_its_basename(self):
        r = self.nsight("install", str(self.src))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.skills / "my-skill" / "SKILL.md").is_file())
        self.assertFalse((self.skills / "my-skill" / ".venv").exists())

    def test_reinstall_mirrors_the_source(self):
        self.nsight("install", str(self.src))
        (self.skills / "my-skill" / "stale").write_text("x")
        r = self.nsight("install", str(self.src))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((self.skills / "my-skill" / "stale").exists())

    def test_install_takes_an_explicit_name(self):
        r = self.nsight("install", str(self.src), "other")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.skills / "other" / "SKILL.md").is_file())

    def test_a_bad_name_is_refused_and_the_other_skills_survive(self):
        keep = self.install_keeper()
        for name in ("..", ".", "a b", ".hidden", "-x"):
            with self.subTest(name=name):
                r = self.nsight("install", str(self.src), name)
                self.assertEqual(r.returncode, 1)
                self.assertIn("invalid skill name", r.stderr)
                self.assertTrue((keep / "SKILL.md").is_file())
                self.assertFalse((self.skills / "SKILL.md").exists())

    def test_a_source_whose_basename_is_dotdot_is_refused(self):
        keep = self.install_keeper()
        r = self.nsight("install", str(self.src / ".."))
        self.assertEqual(r.returncode, 1)
        self.assertTrue((keep / "SKILL.md").is_file())

    def test_list_names_each_skill_and_its_description(self):
        self.nsight("install", str(self.src))
        self.install_keeper()
        r = self.nsight("list")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), ["keepme", "my-skill  — does a thing"])

    def test_list_with_none_installed_says_how_to_install(self):
        self.skills.mkdir(parents=True)
        self.assertIn("nsight skill install", self.nsight("list").stdout)

    def test_rm_removes_only_that_skill(self):
        keep = self.install_keeper()
        self.nsight("install", str(self.src))
        r = self.nsight("rm", "my-skill")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((self.skills / "my-skill").exists())
        self.assertTrue(keep.is_dir())

    def test_rm_refuses_a_bad_name_and_an_unknown_one(self):
        keep = self.install_keeper()
        for name in ("..", ".", "keepme/.."):
            with self.subTest(name=name):
                r = self.nsight("rm", name)
                self.assertEqual(r.returncode, 1)
                self.assertIn("invalid skill name", r.stderr)
        self.assertTrue(keep.is_dir())
        self.assertIn("not found", self.nsight("rm", "nope").stderr)


if __name__ == "__main__":
    unittest.main()
