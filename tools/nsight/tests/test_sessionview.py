#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""libexec/nsight_sessionview.py: what the host asks integrations about a session's work, reading the
agent's `.nsight/` without trusting it. A View reads no file through a link, no FIFO or device, no more
than it is told to; the answers integrations give are cleaned before they reach a terminal; a
module that is broken adds nothing.
"""
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "libexec"))
import nsight_integrations as ci  # noqa: E402
import nsight_sessionview as sv  # noqa: E402


class ViewTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.clone = self.base / "clone"
        (self.clone / ".nsight" / "svc" / "a").mkdir(parents=True)
        (self.clone / ".nsight" / "svc" / "a" / "note").write_text("hello\n")
        self.view = sv.View(self.clone)
        self.addCleanup(self.view.close)

    def test_it_lists_and_reads_plain_files(self):
        self.assertEqual(self.view.list_dir("svc"), ["a"])
        self.assertEqual(self.view.list_dir("svc/a"), ["note"])
        self.assertEqual(self.view.read("svc/a/note"), b"hello\n")
        self.assertTrue(self.view.exists("svc/a/note"))
        self.assertFalse(self.view.exists("svc/a"))
        self.assertEqual(self.view.list_dir("nowhere"), [])
        self.assertIsNone(self.view.read("svc/a/absent"))

    def test_a_link_is_never_followed_and_is_not_listed_as_a_directory(self):
        outside = self.base / "outside"
        (outside / "b").mkdir(parents=True)
        (outside / "b" / "secret").write_text("operator-secret")
        (self.clone / ".nsight" / "svc" / "b").symlink_to(outside / "b")
        (self.clone / ".nsight" / "svc" / "a" / "link").symlink_to(outside / "b" / "secret")
        self.assertEqual(self.view.list_dir("svc/b"), [])
        self.assertIsNone(self.view.read("svc/b/secret"))
        self.assertIsNone(self.view.read("svc/a/link"))
        self.assertFalse(self.view.exists("svc/a/link"))
        (self.clone / ".nsight" / "svc2").symlink_to(outside)
        self.assertEqual(self.view.list_dir("svc2"), [])

    def test_a_fifo_is_neither_read_nor_waited_for(self):
        fifo = self.clone / ".nsight" / "svc" / "a" / "pipe"
        os.mkfifo(fifo)
        out = []
        t = threading.Thread(target=lambda: out.append(self.view.read("svc/a/pipe")), daemon=True)
        t.start()
        t.join(5)
        self.assertFalse(t.is_alive(), "reading a FIFO blocked")
        self.assertEqual(out, [None])
        self.assertFalse(self.view.exists("svc/a/pipe"))

    def test_a_read_is_capped_and_paths_stay_inside_the_nsight_directory(self):
        (self.clone / ".nsight" / "svc" / "a" / "big").write_bytes(b"x" * 5000)
        self.assertEqual(len(self.view.read("svc/a/big", 100)), 100)
        for bad in ("../x", "/etc/passwd", "svc/../../x", ""):
            self.assertIsNone(self.view.read(bad), bad)
            self.assertEqual(self.view.list_dir(bad), [], bad)

    def test_the_nsight_directory_itself_may_be_a_link_that_is_refused(self):
        other = self.base / "other"
        (other / ".nsight").mkdir(parents=True)
        (other / "x").mkdir()
        (other / "x" / ".nsight").symlink_to(other / ".nsight")
        view = sv.View(other / "x")
        self.addCleanup(view.close)
        self.assertEqual(view.list_dir("."), [])


class Answers(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.clone = self.base / "clone"
        (self.clone / ".nsight").mkdir(parents=True)
        self.roots = self.base / "integrations"

    def integration(self, name, source):
        d = self.roots / name
        (d / "agent").mkdir(parents=True)
        (d / "integration.toml").write_text(
            'name = "%s"\ndescription = "a demo"\n[agent]\nsession_view = "agent/session_view.py"\n' % name)
        (d / "agent" / "session_view.py").write_text(source)

    def found(self):
        return ci.discover([self.roots], side="agent")

    def test_spend_and_live_work_come_from_each_integration(self):
        self.integration("aaa", "def external_spend(view):\n    return {'label': 'Aaa', 'usd': 1.5, 'detail': '2 runs'}\n"
                                "def live_work(view):\n    return ['run one may still be going']\n")
        self.integration("bbb", "def external_spend(view):\n    return None\n")
        spend = sv.external_spend(self.found(), self.clone)
        self.assertEqual(spend, [{"label": "Aaa", "usd": 1.5, "detail": "2 runs", "integration": "aaa",
                                  "estimate": False}])
        self.assertEqual(sv.live_work(self.found(), self.clone), ["run one may still be going"])

    def test_answers_are_cleaned_before_they_reach_a_terminal(self):
        self.integration("aaa", "def external_spend(view):\n    return {'label': 'A\\x1b]0;evil\\x07a', 'usd': 2, 'detail': 'x\\ny'}\n"
                                "def live_work(view):\n    return ['bad \\x1b[31mred\\x07 line\\nsecond']\n")
        (spend,) = sv.external_spend(self.found(), self.clone)
        self.assertEqual((spend["label"], spend["detail"]), ("A]0;evila", "xy"))
        self.assertEqual(sv.live_work(self.found(), self.clone), ["bad [31mred line"])

    def test_a_module_that_is_broken_or_answers_wrongly_adds_nothing(self):
        self.integration("aaa", "raise RuntimeError('boom')\n")
        self.integration("bbb", "def external_spend(view):\n    return {'label': 1, 'usd': 'many'}\n"
                                "def live_work(view):\n    return 5\n")
        self.integration("ccc", "def external_spend(view):\n    raise ValueError('boom')\n"
                                "def live_work(view):\n    return ['kept', 7, None, '']\n")
        self.assertEqual(sv.external_spend(self.found(), self.clone), [])
        self.assertEqual(sv.live_work(self.found(), self.clone), ["kept"])

    def test_spend_must_be_a_finite_non_negative_amount(self):
        for i, usd in enumerate(("-1", "float('nan')", "float('inf')", "10 ** 400", "True", "'5'")):
            self.integration("bad%d" % i, "def external_spend(view):\n"
                                          "    return {'label': 'B', 'usd': %s, 'detail': ''}\n" % usd)
        self.integration("big", "def external_spend(view):\n"
                                "    return {'label': 'Big', 'usd': 1e9, 'detail': '', 'estimate': True}\n")
        self.integration("odd", "def external_spend(view):\n"
                                "    return {'label': 'Odd', 'usd': 0, 'detail': '', 'estimate': 'yes'}\n")
        self.assertEqual(sv.external_spend(self.found(), self.clone), [
            {"label": "Big", "usd": 1e7, "detail": "", "integration": "big", "estimate": True},
            {"label": "Odd", "usd": 0.0, "detail": "", "integration": "odd", "estimate": False}])

    def test_an_integration_without_a_view_is_not_asked(self):
        d = self.roots / "plain"
        d.mkdir(parents=True)
        (d / "integration.toml").write_text('name = "plain"\ndescription = "none"\n')
        self.assertEqual(sv.external_spend(self.found(), self.clone), [])
        self.assertEqual(sv.live_work(self.found(), self.clone), [])


if __name__ == "__main__":
    unittest.main()
