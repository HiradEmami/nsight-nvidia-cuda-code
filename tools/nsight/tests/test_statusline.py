#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the footer helper agent/nsight_statusline.py.
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "agent"))
sys.path.insert(0, str(REPO_ROOT / "agent" / "hooks"))
sys.path.insert(0, str(REPO_ROOT / "libexec"))
import nsight_statusline as S  # noqa: E402

DIM, RST, B = "\033[2m", "\033[0m", "\033[1m"
HINT = f"   {DIM}detach: ctrl-\\ ctrl-q{RST}"
PRICES = {"version": 1, "format": "anthropic", "as_of": "2026-12-02", "source": "test",
          "models": {"m*": {"input": 1.0, "output": 1.0}}}


class Fixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "s1"
        (self.root / ".nsight" / "meters").mkdir(parents=True)

    def host(self, **kw):
        (self.root / ".nsight" / "host.json").write_text(json.dumps(kw))

    def caps(self, caps, name=None):
        d = {"limits": {"cost_usd": caps}}
        if name:
            d["name"] = name
        (self.root / ".nsight" / "host.json").write_text(json.dumps(d))

    def meter(self, meter, spent, coverage="complete"):
        (self.root / ".nsight" / "meters" / f"{meter}.json").write_text(json.dumps(
            {"meter": meter, "essential": True, "unit": "usd", "spent": spent, "cap": None,
             "coverage": coverage, "as_of": 1.0}))

    def inference(self, counts, prices):
        d = self.root / ".nsight" / "meters" / "inference"
        d.mkdir(parents=True, exist_ok=True)
        (d / "counts.json").write_text(json.dumps(
            {"version": 1, "models": counts, "incomplete": 0, "unparsed": 0, "updated": 1.0}))
        (self.root / ".nsight" / "prices.json").write_text(json.dumps(prices))

    def session(self, text):
        (self.root / ".nsight" / "session.yaml").write_text(text)

    def stdin(self, ctx=None):
        d = {"workspace": {"current_dir": str(self.root)}}
        if ctx is not None:
            d["context_window"] = {"used_percentage": ctx}
        return json.dumps(d)


class Segments(Fixture):
    def test_name_substrate_and_context_segments(self):
        self.host(name="s1")
        self.session("schema: 1\nsubstrate:\n  kind: modal\n  gpu: H100\n")
        self.assertEqual(S.render(self.stdin(42), "/x"),
                         f"{B}⬢ s1{RST} {DIM}·{RST} modal:h100 {DIM}·{RST} ctx 42%{HINT}")
        self.assertEqual(S.render(self.stdin(42.7), "/x"),
                         f"{B}⬢ s1{RST} {DIM}·{RST} modal:h100 {DIM}·{RST} ctx 42%{HINT}")
        self.assertEqual(S.render(self.stdin(), "/x"),
                         f"{B}⬢ s1{RST} {DIM}·{RST} modal:h100{HINT}")
        self.session("schema: 1\nsubstrate:\n  kind: local\n")
        self.assertEqual(S.render(self.stdin(5), "/x"),
                         f"{B}⬢ s1{RST} {DIM}·{RST} local {DIM}·{RST} ctx 5%{HINT}")
        (self.root / ".nsight" / "session.yaml").unlink()
        self.assertEqual(S.render(self.stdin(5), "/x"),
                         f"{B}⬢ s1{RST} {DIM}·{RST} ctx 5%{HINT}")
        (self.root / ".nsight" / "host.json").unlink()
        self.assertEqual(S.render(self.stdin(), "/x"), f"{B}⬢ s1{RST}{HINT}")

    def test_bad_stdin_still_renders(self):
        cwd = str(self.root)
        want = f"{B}⬢ s1{RST}{HINT}"
        for text in ("", "not json", json.dumps({"context_window": {"used_percentage": None}})):
            self.assertEqual(S.render(text, cwd), want)

    def test_no_nsight_dir_falls_back_to_basename(self):
        bare = Path(self._tmp.name) / "bare"
        bare.mkdir()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            out = S.render("", str(bare))
        self.assertEqual(out, f"{B}⬢ bare{RST}{HINT}")
        self.assertEqual(err.getvalue(), "")

    def test_main_never_raises(self):
        out = io.StringIO()
        with mock.patch.object(S, "render", side_effect=RuntimeError("boom")), \
                mock.patch("sys.stdin", io.StringIO("")), \
                mock.patch("os.getcwd", return_value="/a/b/c"), \
                contextlib.redirect_stdout(out):
            S.main()
        self.assertEqual(out.getvalue(), f"{B}⬢ c{RST}\n")

    def test_meter_segments_follow_the_line(self):
        self.host(name="s1")
        self.meter("modal", 3.2)
        self.assertEqual(S.render(self.stdin(1), "/x"),
                         f"{B}⬢ s1{RST} {DIM}·{RST} ctx 1% {DIM}·{RST} modal $3.20{HINT}")


class Segments(Fixture):
    def test_two_meters_with_caps(self):
        self.caps({"inference": 20, "modal": 10})
        self.inference({"m": {"input": 12_400_000}}, PRICES)
        self.meter("modal", 3.2)
        self.assertEqual(S.meter_segments(str(self.root)),
                         ["inference $12.40/$20", "modal $3.20/$10"])

    def test_uncapped_meter_shows_spend_only(self):
        self.meter("modal", 3.2)
        self.assertEqual(S.meter_segments(str(self.root)), ["modal $3.20"])

    def test_idle_uncapped_meter_shows_nothing(self):
        self.meter("modal", 0)
        self.assertEqual(S.meter_segments(str(self.root)), [])

    def test_idle_capped_meter_shows_its_cap(self):
        self.caps({"modal": 10})
        self.meter("modal", 0)
        self.assertEqual(S.meter_segments(str(self.root)), ["modal $0.00/$10"])

    def test_idle_inference_still_shows(self):
        self.inference({"m": {"input": 0}}, PRICES)
        self.assertEqual(S.meter_segments(str(self.root)), ["inference $0.00"])

    def test_partial_coverage_adds_est(self):
        self.meter("modal", 3.2, "partial")
        self.assertEqual(S.meter_segments(str(self.root)), ["modal $3.20 est."])

    def test_near_cap_marker_boundaries(self):
        self.caps({"modal": 10})
        for spent, mark in ((8.0, True), (7.99, False), (10.5, True)):
            self.meter("modal", spent)
            seg = S.meter_segments(str(self.root))[0]
            self.assertEqual(seg.endswith(" !"), mark, seg)

    def test_near_cap_marker_exact_80_percent_of_decimal_caps(self):
        for spent, cap, mark in ((0.72, 0.9, True), (1.44, 1.8, True), (2.28, 2.85, True),
                                 (7.99, 10, False), (8.0, 10, True), (10.5, 10, True)):
            self.caps({"modal": cap})
            self.meter("modal", spent)
            seg = S.meter_segments(str(self.root))[0]
            self.assertEqual(seg.endswith(" !"), mark, seg)

    def test_order_inference_first_then_alphabetical(self):
        self.inference({"m": {"input": 1_000_000}}, PRICES)
        for m in ("zed", "alpha", "modal"):
            self.meter(m, 1)
        self.assertEqual([s.split()[0] for s in S.meter_segments(str(self.root))],
                         ["inference", "alpha", "modal", "zed"])

    def test_cap_without_reading_shows_nothing(self):
        self.caps({"modal": 10})
        self.assertEqual(S.meter_segments(str(self.root)), [])

    def test_no_cost_reported_text(self):
        prices = {**PRICES, "cost": "reported"}
        self.inference({"m": {"responses": 2, "cost_n": 0, "input": 100, "output": 50}}, prices)
        self.assertEqual(S.meter_segments(str(self.root)),
                         ["inference $0.00 (no cost reported)"])
        self.caps({"inference": 20})
        self.assertEqual(S.meter_segments(str(self.root)),
                         ["inference $0.00/$20 (no cost reported)"])


class ProjectDir(Fixture):
    def setUp(self):
        super().setUp()
        self.host(name="s1")
        self.meter("modal", 3.2)
        self.session("substrate:\n  kind: local\n")
        self.sub = self.root / "src" / "deep"
        self.sub.mkdir(parents=True)

    def test_project_dir_beats_a_subdirectory_current_dir(self):
        stdin = json.dumps({"workspace": {"project_dir": str(self.root), "current_dir": str(self.sub)}})
        out = S.render(stdin, "/nonexistent")
        self.assertIn("s1", out)
        self.assertIn("modal $3.20", out)
        self.assertEqual(out, S.render(self.stdin(), "/nonexistent"))

    def test_subdirectory_current_dir_alone_has_no_clone(self):
        stdin = json.dumps({"workspace": {"current_dir": str(self.sub)}})
        self.assertNotIn("modal", S.render(stdin, "/nonexistent"))

    def test_absent_project_dir_falls_back_to_current_dir(self):
        self.assertIn("modal $3.20", S.render(self.stdin(), "/nonexistent"))

    def test_empty_or_non_string_project_dir_is_ignored(self):
        for bad in ("", 5, None, ["x"], {"a": 1}):
            stdin = json.dumps({"workspace": {"project_dir": bad, "current_dir": str(self.root)}})
            self.assertEqual(S.render(stdin, "/nonexistent"), S.render(self.stdin(), "/nonexistent"))


class WrapperTests(Fixture):
    def run_wrapper(self, stdin, cwd, script=None):
        env = dict(os.environ, PYTHONPATH=str(REPO_ROOT / "libexec"))
        env["PATH"] = str(REPO_ROOT / "agent" / "hooks") + os.pathsep + env["PATH"]
        p = subprocess.run(["bash", script or str(REPO_ROOT / "agent" / "statusline.sh")],
                           input=stdin, capture_output=True, text=True, env=env, cwd=cwd)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, "")
        return p.stdout

    def test_project_file_shadowing_the_stdlib_does_not_break_the_footer(self):
        self.host(name="s1")
        self.meter("modal", 3.2)
        (self.root / "json.py").write_text("raise RuntimeError('shadowed')\n")
        (self.root / "copy.py").write_text("raise RuntimeError('shadowed')\n")
        stdin = self.stdin(42)
        out = self.run_wrapper(stdin, str(self.root))
        self.assertIn("modal $3.20", out)

    def test_wrapper_falls_back_when_the_module_cannot_be_imported(self):
        with tempfile.TemporaryDirectory() as d:
            script = Path(d) / "statusline.sh"
            script.write_text((REPO_ROOT / "agent" / "statusline.sh").read_text())
            out = self.run_wrapper(self.stdin(42), str(self.root), script=str(script))
        self.assertEqual(out, f"{B}⬢ s1{RST}\n")

    def test_wrapper_prints_the_rendered_footer(self):
        self.host(name="s1")
        self.meter("modal", 3.2)
        stdin = self.stdin(42)
        out = self.run_wrapper(stdin, str(self.root))
        self.assertIn("modal $3.20", out)
        self.assertEqual(out, S.render(stdin, str(self.root)) + "\n")

    def test_wrapper_works_from_another_cwd(self):
        self.host(name="s1")
        self.meter("modal", 3.2)
        stdin = self.stdin(42)
        with tempfile.TemporaryDirectory() as other:
            out = self.run_wrapper(stdin, other)
        self.assertEqual(out, S.render(stdin, other) + "\n")
        self.assertIn("s1", out)


class Settings(unittest.TestCase):
    def test_footer_reruns_on_a_timer(self):
        """A cap changed on the host reaches an idle session's footer: Claude Code re-runs
        the command on its own events only, and none fires when the host changes a file."""
        bar = json.loads((REPO_ROOT / "agent" / "settings.json").read_text())["statusLine"]
        self.assertEqual(bar["command"], "/usr/local/libexec/nsight/statusline.sh")
        self.assertIs(type(bar["refreshInterval"]), int)
        self.assertGreaterEqual(bar["refreshInterval"], 1)


if __name__ == "__main__":
    unittest.main()
