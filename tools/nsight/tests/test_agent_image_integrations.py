#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The agent image carries each integration's descriptor and agent/ files, found by the registry:
the Dockerfile's install step (`nsight-integrations install`) is run here against a temporary directory, and what it leaves is
read the way nsight-run reads it in the image.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "libexec"))
import nsight_integrations  # noqa: E402
import nsight_substrate  # noqa: E402

DOCKERFILE = REPO / "harness" / "images" / "agent" / "Dockerfile"
TOOL = REPO / "libexec" / "nsight-integrations"


def copy_step():
    """The shell of the RUN that follows `COPY integrations/`, with its Dockerfile
    continuations joined."""
    text = DOCKERFILE.read_text()
    start = text.index("COPY integrations/ /tmp/integrations/")
    run = text[text.index("RUN ", start):]
    lines = []
    for line in run.splitlines():  # one instruction: lines up to the first without a continuation
        lines.append(line)
        if not line.rstrip().endswith("\\"):
            break
    return " ".join(l.rstrip().rstrip("\\") for l in lines)[len("RUN "):]


class Baking(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.src, self.dst = self.root / "integrations", self.root / "libexec"
        self.dst.mkdir()

    def make(self, name, with_agent=True):
        d = self.src / name
        (d / "host").mkdir(parents=True)
        (d / "tests").mkdir()
        (d / "host" / "broker").write_text("host code\n")
        (d / "tests" / "test_x.py").write_text("tests\n")
        (d / "integration.toml").write_text(
            'name = "%s"\ndescription = "x"\n[broker]\n'
            'state = "%s/sessions"\n[substrate]\nkind = "%s"\n%s' % (name, name, name,
                                           '[agent]\nsession_view = "agent/session_view.py"\n'
                                           if with_agent else ""))
        if with_agent:
            (d / "agent").mkdir()
            (d / "agent" / "session_view.py").write_text("def live_work(view):\n    return []\n")

    def run_step(self):
        # The step removes its source directory when it is done: it runs only on copies in this
        # test's temporary directory, never on a directory of the repository.
        for d in (self.src, self.dst):
            assert self.root.resolve() in d.resolve().parents, "%s is outside %s" % (d, self.root)
        (self.root / "bin").mkdir(exist_ok=True)
        # The installer is named by a placeholder until the image's paths are rewritten: the
        # interpreter's own path (/usr/local/bin/python3 in some images) is not one of them.
        script = (copy_step()
                  .replace("/usr/local/libexec/nsight/nsight-integrations", "@INSTALLER@")
                  .replace("/tmp/integrations", str(self.src))
                  .replace("/usr/local/libexec/nsight", str(self.dst))
                  .replace("/usr/local/share/nsight/knowledge", str(self.root / "knowledge"))
                  .replace("/usr/local/bin", str(self.root / "bin"))
                  .replace("@INSTALLER@", "%s %s" % (sys.executable, TOOL)))
        done = subprocess.run(["bash", "-c", "set -e\n" + script], capture_output=True,
                              text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_the_descriptor_and_agent_files_are_carried_and_nothing_else(self):
        self.make("demo")
        (self.src / "README.md").write_text("not an integration\n")
        (self.src / "stray").mkdir()
        self.run_step()
        baked = self.dst / "integrations"
        self.assertEqual(sorted(p.name for p in baked.iterdir()), ["demo"])
        self.assertEqual(sorted(p.name for p in (baked / "demo").iterdir()),
                         ["agent", "integration.toml"])
        self.assertFalse((self.src.parent / "tmp").exists())

    def test_what_is_baked_is_what_the_registry_finds(self):
        self.make("demo")
        self.make("other", with_agent=False)
        self.run_step()
        found = nsight_integrations.discover([self.dst / "integrations"], side="agent")
        self.assertEqual(found.problems, [])
        self.assertEqual([s.kind for s in found.substrates()], ["demo", "other"])
        self.assertEqual([n for n, _ in found.session_views()], ["demo"])
        self.assertEqual(nsight_substrate.kinds(roots=[self.dst / "integrations"]), ["demo", "other"])

    def test_what_is_in_agent_bin_is_executable_and_linked_onto_the_path(self):
        self.make("demo")
        (self.src / "demo" / "agent" / "bin").mkdir()
        (self.src / "demo" / "agent" / "bin" / "demo-tool").write_text("#!/bin/sh\necho hi\n")
        (self.src / "demo" / "agent" / "bin" / "demo-tool").chmod(0o644)
        self.make("other", with_agent=False)
        self.run_step()
        baked = self.dst / "integrations" / "demo" / "agent" / "bin" / "demo-tool"
        self.assertTrue(os.access(baked, os.X_OK))
        link = self.root / "bin" / "demo-tool"
        self.assertTrue(link.is_symlink())
        self.assertEqual(Path(os.path.realpath(link)), Path(os.path.realpath(baked)))
        self.assertEqual(subprocess.run([str(link)], capture_output=True, text=True).stdout, "hi\n")

    def test_an_empty_integrations_directory_bakes_nothing_and_still_builds(self):
        self.src.mkdir()
        self.run_step()
        self.assertEqual(list((self.dst / "integrations").iterdir()), [])

    def test_the_image_carries_the_modules_nsight_summary_needs_to_ask_a_view(self):
        text = DOCKERFILE.read_text()
        self.assertRegex(text, r"COPY libexec/nsight-run[^\n]*nsight_sessionview\.py[^\n]*nsight_safefs\.py")

    def test_the_real_integrations_bake_to_a_loadable_set(self):
        shutil.copytree(REPO / "integrations", self.src,
                        ignore=shutil.ignore_patterns("__pycache__"))
        self.run_step()
        found = nsight_integrations.discover([self.dst / "integrations"], side="agent")
        self.assertEqual(found.problems, [])
        kinds = nsight_substrate.kinds(roots=[self.dst / "integrations"])
        self.assertEqual(sorted(kinds), sorted(s.kind for s in found.substrates()))

    def test_the_modules_the_image_needs_are_copied_with_nsight_run(self):
        text = DOCKERFILE.read_text()
        copy = re.search(r"COPY (libexec/nsight-run [^\n]*) /usr/local/libexec/nsight/", text).group(1)
        for name in ("nsight-run", "nsight-notify-send", "nsight-integrations", "nsight_jobs.py",
                     "nsight_substrate.py", "nsight_integrations.py", "nsight_pricing.py"):
            self.assertIn("libexec/" + name, copy)

    def test_the_shared_pricing_module_is_baked_beside_the_hooks_dir_and_not_executable(self):
        # _nsight_limits finds nsight_pricing in the parent of its own directory.
        text = DOCKERFILE.read_text()
        self.assertIn("COPY agent/hooks/ /usr/local/libexec/nsight/hooks/", text)
        self.assertRegex(text, r"chmod -x [^\n]*/usr/local/libexec/nsight/nsight_pricing\.py")


if __name__ == "__main__":
    unittest.main()
