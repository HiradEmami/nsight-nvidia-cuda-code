#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""nsight-summary (run by `nsight session accept`, review and summary on the host) reads the
agent's transcripts and .nsight files: a FIFO there must not hang it, a symlink (to /dev/zero,
or to an operator file) must not be followed.
"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.limits import run_limited

REPO = Path(__file__).resolve().parent.parent
SUMMARY = REPO / "libexec" / "nsight-summary"
NAME = "calm-wide-river"
SLUG = "-home-nsight-user--nsight-sessions-" + NAME
TURN = {"type": "assistant", "timestamp": "2026-01-01T00:00:00Z",
        "message": {"model": "claude-sonnet-4-5", "role": "assistant", "content": [],
                    "usage": {"input_tokens": 10, "output_tokens": 5}}}


class SummarySafe(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.home = self.base / "nsight"
        self.project = self.home / "projects" / SLUG
        self.project.mkdir(parents=True)
        self.nsight = self.base / "sessions" / NAME / ".nsight"
        self.nsight.mkdir(parents=True)
        (self.project / "0b6e1d2c-3f4a-4b5c-8d9e-0123456789ab.jsonl").write_text(
            json.dumps(TURN) + "\n")
        self.secret = self.base / "secret"
        self.secret.write_text("GOAL: operator-secret\n")

    def summary(self, **limits):
        # Limited: the unfixed code read /dev/zero into memory without bound.
        r = run_limited([str(SUMMARY), NAME], timeout=30, **limits,
                        env=dict(os.environ, NSIGHT_HOME=str(self.home),
                                 NSIGHT_SESSIONS=str(self.base / "sessions")))
        self.assertIsNone(r.stopped, r.stderr)
        return r

    def test_fifos_do_not_hang_it(self):
        os.mkfifo(self.project / "fifo.jsonl")
        (self.project / "sub" / "subagents").mkdir(parents=True)
        os.mkfifo(self.project / "sub" / "subagents" / "agent-1.jsonl")
        os.mkfifo(self.nsight / "goal.md")
        (self.nsight / "demo" / "c1").mkdir(parents=True)
        os.mkfifo(self.nsight / "demo" / "c1" / "cost.json")
        r = self.summary()
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_symlinks_are_not_followed(self):
        (self.project / "zero.jsonl").symlink_to("/dev/zero")
        (self.project / "sub").symlink_to(self.base)  # a directory link on the way
        (self.nsight / "goal.md").symlink_to(self.secret)
        r = self.summary()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("operator-secret", r.stdout)

    def test_a_large_transcript_is_streamed_in_bounded_memory(self):
        # Streamed, the reader stays near 60 MiB of RSS. 4 MiB of "{}" lines, kept as parsed
        # entries, is over the 128 MiB limit here.
        with open(self.project / "big.jsonl", "w") as f:
            line = "{}\n" * 4096
            for _ in range((4 << 20) // len(line)):
                f.write(line)
        r = self.summary(mem=128 << 20)
        self.assertEqual(r.returncode, 0, r.stderr[-500:])

    def test_distinct_tool_names_past_the_cap_count_as_other(self):
        # One kept counter per distinct tool name: past 10,000 names they count as "other".
        with open(self.project / "names.jsonl", "w") as f:
            for i in range(20_000):
                f.write('{"type":"assistant","message":{"id":"m%d","model":"x%d","usage":'
                        '{"input_tokens":1},"content":[{"type":"tool_use","name":"t%d"}]}}\n'
                        % (i, i, i))
        r = self.summary()
        self.assertEqual(r.returncode, 0, r.stderr[-500:])
        self.assertRegex(r.stdout, r"(?m)^ +other +10000$")

    def test_a_non_numeric_usage_value(self):
        bad = dict(TURN, message=dict(TURN["message"], id="m1", usage={"input_tokens": "x",
                                                                      "output_tokens": [1]}))
        (self.project / "bad.jsonl").write_text(json.dumps(bad) + "\n")
        r = self.summary()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_odd_lines_do_not_crash_it(self):
        deep = "[" * 100000 + "]" * 100000
        (self.project / "odd.jsonl").write_text("\n".join(
            ["[]", "1", '"s"', "null", deep, json.dumps({"type": "assistant", "message": []}),
             json.dumps({"type": "assistant", "message": {"content": [1, None, "x"]}}),
             json.dumps(TURN)]) + "\n")
        r = self.summary()
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(r.returncode, 0, r.stderr)

    def meters(self):
        """The host's session directory, with a valid modal reading and inference files."""
        host = self.home / "sessions" / NAME
        (host / "meters" / "inference").mkdir(parents=True)
        (host / "meters" / "modal.json").write_text(json.dumps(
            {"meter": "modal", "essential": True, "unit": "usd", "spent": 1.5, "cap": None,
             "coverage": "complete", "as_of": 1.0}))
        (host / "prices.json").write_text(json.dumps(
            {"version": 1, "format": "openai", "models": {"*": {"input": 1.0}}}))
        (host / "meters" / "inference" / "counts.json").write_text(json.dumps(
            {"version": 1, "models": {"m": {"input": 1000000}}}))
        return host

    def test_meter_files_are_read_without_following_a_link(self):
        host = self.meters()
        other = self.base / "other.json"
        other.write_text(json.dumps({"meter": "evil", "unit": "usd", "spent": 7}))
        (host / "meters" / "evil.json").symlink_to(other)
        (host / "meters" / "inference" / "counts.json").unlink()
        (host / "meters" / "inference" / "counts.json").symlink_to(self.base / "nowhere")
        os.mkfifo(host / "meters" / "fifo.json")
        r = self.summary()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("modal                ~$1.50", r.stdout)
        self.assertNotIn("evil", r.stdout)
        self.assertNotIn("inference", r.stdout)

    def test_a_linked_meters_directory_or_prices_file_is_not_read(self):
        host = self.meters()
        real = self.base / "real-meters"
        (host / "meters").rename(real)
        (host / "meters").symlink_to(real)
        r = self.summary()
        self.assertIn("no metered spend recorded", r.stdout, r.stderr)
        (host / "meters").unlink()
        (real).rename(host / "meters")
        (host / "prices.json").rename(self.base / "prices.json")
        (host / "prices.json").symlink_to(self.base / "prices.json")
        r = self.summary()
        self.assertIn("inference            unpriced", r.stdout)  # the prices are not read
        self.assertIn("modal", r.stdout)

    def test_oversized_or_corrupt_meter_files_are_no_data(self):
        host = self.meters()
        (host / "meters" / "big.json").write_text(json.dumps(
            {"meter": "big", "unit": "usd", "spent": 1, "pad": "x" * (64 << 10)}))
        (host / "meters" / "bad.json").write_text("{not json")
        (host / "meters" / "deep.json").write_text("[" * 10000)
        (host / "prices.json").write_text("[" * 100000 + "]" * 100000)
        (host / "host.json").write_text("{\"limits\": 5}")
        r = self.summary()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertNotIn("big", r.stdout)
        self.assertIn("inference            unpriced", r.stdout)  # the prices are not read
        self.assertIn("modal                ~$1.50", r.stdout)

    def test_a_symlinked_transcript_dir_is_not_read(self):
        other = self.base / "other"
        other.mkdir()
        (other / "x.jsonl").write_text(json.dumps(TURN) + "\n")
        for p in self.project.iterdir():
            p.unlink()
        self.project.rmdir()
        self.project.symlink_to(other)
        r = self.summary()
        self.assertIn("no data found", r.stdout)


if __name__ == "__main__":
    unittest.main()
