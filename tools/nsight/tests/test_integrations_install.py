#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""`nsight-integrations install`: copy each integration of a source tree where one side of the system
reads it. The host gets the descriptor, host/ and agent/; the agent image gets the descriptor and
agent/, with agent/knowledge/ merged into the knowledge tree and agent/bin/ put on the PATH.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / "libexec" / "nsight-integrations"

TOML = 'name = "%s"\ndescription = "x"\n'


class Install(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.src, self.dst = self.root / "src", self.root / "dst"
        self.knowledge, self.bin = self.root / "knowledge", self.root / "bin"

    def make(self, name, files=()):
        d = self.src / name
        d.mkdir(parents=True)
        (d / "integration.toml").write_text(TOML % name)
        for rel in files:
            (d / rel).parent.mkdir(parents=True, exist_ok=True)
            (d / rel).write_text("x\n")
        return d

    def install(self, side, *extra, check=True):
        cmd = [sys.executable, str(TOOL), "install", "--side", side, "--from", str(self.src),
               "--to", str(self.dst), *extra]
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if check:
            self.assertEqual(done.returncode, 0, done.stderr)
        return done

    def names(self, path):
        return sorted(str(p.relative_to(path)) for p in path.rglob("*") if p.is_file() or p.is_symlink())

    def test_the_host_gets_the_descriptor_host_and_agent_and_not_the_tests(self):
        self.make("demo", ["host/broker", "agent/session_view.py", "tests/test_x.py",
                           "host/__pycache__/x.pyc"])
        self.install("host")
        self.assertEqual(self.names(self.dst), ["demo/agent/session_view.py", "demo/host/broker",
                                                "demo/integration.toml"])

    def test_the_agent_gets_the_descriptor_and_agent_and_not_the_host(self):
        self.make("demo", ["host/broker", "agent/session_view.py", "tests/test_x.py"])
        self.install("agent")
        self.assertEqual(self.names(self.dst), ["demo/agent/session_view.py", "demo/integration.toml"])

    def test_what_is_not_an_integration_is_left_alone(self):
        self.make("demo")
        (self.src / "README.md").write_text("not one\n")
        (self.src / "stray").mkdir()
        self.install("agent")
        self.assertEqual(sorted(p.name for p in self.dst.iterdir()), ["demo"])

    def test_an_empty_source_installs_nothing(self):
        self.src.mkdir()
        self.install("agent")
        self.assertEqual(list(self.dst.iterdir()), [])

    def test_a_second_install_replaces_an_integration_it_does_not_add_to_it(self):
        self.make("demo", ["agent/old.py"])
        self.install("agent")
        (self.src / "demo" / "agent" / "old.py").unlink()
        (self.src / "demo" / "agent" / "new.py").write_text("x\n")
        self.install("agent")
        self.assertEqual(self.names(self.dst / "demo" / "agent"), ["new.py"])

    def test_knowledge_is_merged_into_the_knowledge_tree_and_leaves_the_agent_copy(self):
        self.make("demo", ["agent/knowledge/demo/overview.md"])
        self.make("other", ["agent/knowledge/other/a.md"])
        self.install("agent", "--knowledge", str(self.knowledge))
        self.assertEqual(self.names(self.knowledge), ["demo/overview.md", "other/a.md"])
        self.assertFalse((self.dst / "demo" / "agent" / "knowledge").exists())

    def test_bin_is_made_executable_and_linked_onto_the_path(self):
        d = self.make("demo", ["agent/bin/demo-tool"])
        (d / "agent" / "bin" / "demo-tool").write_text("#!/bin/sh\necho hi\n")
        (d / "agent" / "bin" / "demo-tool").chmod(0o644)
        self.bin.mkdir()
        self.install("agent", "--bin", str(self.bin))
        link = self.bin / "demo-tool"
        self.assertTrue(link.is_symlink())
        self.assertTrue(os.access(link, os.X_OK))
        self.assertEqual(subprocess.run([str(link)], capture_output=True, text=True).stdout, "hi\n")

    def test_two_integrations_cannot_put_one_name_on_the_path(self):
        self.make("one", ["agent/bin/tool"])
        self.make("two", ["agent/bin/tool"])
        self.bin.mkdir()
        done = self.install("agent", "--bin", str(self.bin), check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("tool", done.stderr)

    def test_knowledge_and_bin_are_for_the_agent_side_only(self):
        self.make("demo")
        done = self.install("host", "--bin", str(self.bin), check=False)
        self.assertEqual(done.returncode, 2)
        self.assertIn("agent side's", done.stderr)

    def test_the_real_integrations_install_on_both_sides_and_are_found_there(self):
        sys.path.insert(0, str(REPO / "libexec"))
        import nsight_integrations as ci
        self.src = REPO / "integrations"
        for side in ("host", "agent"):
            self.dst = self.root / side
            self.install(side)
            found = ci.discover([self.dst], side=side)
            self.assertEqual(found.problems, [], side)
            self.assertTrue(found.integrations, side)


if __name__ == "__main__":
    unittest.main()
