#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for agent/hooks/_nsight_hooklib.py: rehome_report, the role directories,
format_artifacts and the frontier's pointers.
"""
import os
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "agent" / "hooks"))
import _nsight_hooklib as L  # noqa: E402


class TestRehomeReport(unittest.TestCase):
    """rehome_report MOVES a subagent's prose report to an immutable per-event
    path; uniqueness is the hook's (via the event index), not the agent's, and no
    overwritable natural-path copy is left behind."""

    def _root(self):
        import tempfile
        return Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_moves_to_indexed_path(self):
        import os
        root = self._root()
        (root / ".nsight").mkdir(parents=True)
        (root / ".nsight/handoff.md").write_text("narrative")
        ptr = L.rehome_report(root, 3, "adversary", ".nsight/handoff.md")
        self.assertEqual(ptr, ".nsight/summaries/0003-adversary.md")
        self.assertEqual((root / ptr).read_text(), "narrative")
        # MOVED — the transient handoff file is gone (no natural path lingers)
        self.assertFalse((root / ".nsight/handoff.md").exists())
        # FROZEN — the immutable report is read-only (a later overwrite fails loud).
        self.assertFalse(os.stat(root / ptr).st_mode & 0o222)

    def test_missing_report_returns_none(self):
        root = self._root()
        self.assertIsNone(L.rehome_report(root, 0, "apply", ".nsight/absent.md"))

    def test_none_report_returns_none(self):
        self.assertIsNone(L.rehome_report(self._root(), 0, "apply", None))

    def test_index_disambiguates_same_subagent(self):
        # Two passes of the same subagent produce distinct immutable files, each
        # preserved — even though the handoff path is reused between passes.
        root = self._root()
        (root / ".nsight").mkdir(parents=True)
        (root / ".nsight/handoff.md").write_text("pass1")
        p1 = L.rehome_report(root, 0, "verify", ".nsight/handoff.md")
        (root / ".nsight/handoff.md").write_text("pass2")  # reused handoff path
        p2 = L.rehome_report(root, 5, "verify", ".nsight/handoff.md")
        self.assertNotEqual(p1, p2)
        self.assertEqual((root / p1).read_text(), "pass1")  # pass1 preserved immutably
        self.assertEqual((root / p2).read_text(), "pass2")


class TestRoleDirectories(unittest.TestCase):
    """A role's number is its first dispatch event's index: its artifact directory and its
    report carry it, and nothing is renamed."""

    def _root(self):
        import tempfile
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / ".nsight/artifacts").mkdir(parents=True)
        return root

    def test_a_role_is_numbered_by_its_first_dispatch(self):
        events = [{"role": "seed"}, {"role": "dispatch", "outcome": {"of": "verify"}, "agent_id": "a1"},
                  {"role": "dispatch", "outcome": {"of": "verify"}, "agent_id": "a1"}]
        self.assertEqual(L.role_index(events, "a1"), 1)
        self.assertIsNone(L.role_index(events, "other"))
        self.assertIsNone(L.role_index(events, None))
        self.assertEqual(L.role_dir(7, "verify"), ".nsight/artifacts/0007-verify")

    def test_freezing_keeps_names_and_modes_without_write_bits(self):
        root = self._root()
        d = root / ".nsight/artifacts/0007-verify"
        (d / "sub").mkdir(parents=True)
        (d / "bench").write_bytes(b"#!/bin/sh\n")
        (d / "bench").chmod(0o755)
        (d / "sub" / "cand.nsys-rep").write_bytes(b"x")
        L.freeze_dir(root, ".nsight/artifacts/0007-verify")
        self.assertEqual((d / "bench").stat().st_mode & 0o777, 0o555)
        self.assertEqual((d / "sub" / "cand.nsys-rep").stat().st_mode & 0o222, 0)
        self.assertTrue(os.access(d, os.W_OK))  # directories stay writable

    def test_freezing_a_missing_directory_does_nothing(self):
        L.freeze_dir(self._root(), ".nsight/artifacts/0001-apply")

    def test_the_report_carries_the_roles_number(self):
        root = self._root()
        (root / ".nsight/context").mkdir(parents=True)
        (root / ".nsight/context/r.md").write_text("see .nsight/artifacts/0007-verify/cand.sqlite\n")
        pointer = L.rehome_report(root, 7, "verify", ".nsight/context/r.md")
        self.assertEqual(pointer, ".nsight/summaries/0007-verify.md")
        self.assertEqual((root / pointer).read_text(), "see .nsight/artifacts/0007-verify/cand.sqlite\n")


class TestFormatArtifacts(unittest.TestCase):
    """The ARTIFACTS: value. A short list is printed whole; a long one names each artifact
    directory once with its file count, so a verify that swept dozens of captures does not
    flood every brief that threads the line."""

    def test_short_list_is_listed_whole(self):
        paths = [f".nsight/artifacts/verify-abc/f{i}.log" for i in range(L.ARTIFACTS_LISTED_MAX)]
        self.assertEqual(L.format_artifacts(paths), ", ".join(paths))

    def test_long_list_groups_by_top_level_directory(self):
        paths = ([".nsight/artifacts/0006-verify-gate.log"]
                 + [f".nsight/artifacts/verify-abc/pairs/p{i}/A.nsys-rep" for i in range(8)]
                 + [".nsight/context/verify-analysis.md"]
                 + [f".nsight/artifacts/verify-ckpt/run{i}.log" for i in range(3)])
        self.assertEqual(
            L.format_artifacts(paths),
            ".nsight/artifacts/0006-verify-gate.log, .nsight/artifacts/verify-abc/ (8 files), "
            ".nsight/context/verify-analysis.md, .nsight/artifacts/verify-ckpt/ (3 files)")


class TestFrontierPointers(unittest.TestCase):
    """REPORT: and ARTIFACTS: point at the newest output the fold took, never at a Stop it
    ignored."""

    def test_an_ignored_stop_is_no_pointer(self):
        import tempfile
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def ev(i, role, outcome, **extra):
            return dict({"id": f"{i:08x}", "ts": "2026-01-01T00:00:00Z", "role": role,
                         "outcome": outcome, "summary": []}, **extra)

        verified = {"verdict": "verified", "evidence_level": "mechanical",
                    "claim": {"kind": "objective", "material": 1.0}}
        events = [
            ev(0, "seed", {}),
            ev(1, "propose", {"proposal": {"intent": "baseline"}}),
            ev(2, "apply", {"outcome": "committed", "commit": "c1"}, agent_id="p1",
               summary_pointer=".nsight/summaries/0002-apply.md"),
            ev(3, "dispatch", {"of": "verify"}, agent_id="v1"),
            ev(4, "dispatch", {"of": "verify"}, agent_id="v2"),
            ev(5, "verify", dict(verified, artifacts=[".nsight/artifacts/x"]), agent_id="v1",
               summary_pointer=".nsight/summaries/0005-verify.md"),
        ]
        import _nsight_fold
        self.assertIn("running under another agent", _nsight_fold.fold_frontier(events)["ignored"][events[-1]["id"]])
        text = L.frontier_text(events, root)
        self.assertIn("REPORT: .nsight/summaries/0002-apply.md", text)
        self.assertNotIn("0005-verify", text)
        self.assertNotIn("ARTIFACTS:", text)


class TestParseOutcomeRecord(unittest.TestCase):
    """The JSON outcome-record extractor: tolerant extraction, strict parse."""

    P = staticmethod(L.parse_outcome_record)

    def test_plain_object(self):
        self.assertEqual(self.P('{"a": 1, "b": "x"}'), {"a": 1, "b": "x"})

    def test_json_fence(self):
        self.assertEqual(self.P('```json\n{"a": 1}\n```'), {"a": 1})

    def test_preamble_and_postamble_stripped(self):
        self.assertEqual(
            self.P('Here is my outcome:\n{"a": 1}\nLet me know if you need more.'),
            {"a": 1})

    def test_nested_braces_balanced(self):
        self.assertEqual(self.P('{"a": {"b": 2}, "c": 3}'), {"a": {"b": 2}, "c": 3})

    def test_brace_inside_string_not_miscounted(self):
        self.assertEqual(self.P('{"note": "has a } brace", "n": 1}'),
                         {"note": "has a } brace", "n": 1})

    def test_malformed_returns_none(self):
        self.assertIsNone(self.P('{"a": }'))

    def test_no_object_returns_none(self):
        self.assertIsNone(self.P('just prose, Speedup: 20% faster'))

    def test_top_level_array_returns_none(self):
        # A JSON array is not an outcome record (must be an object).
        self.assertIsNone(self.P('[1, 2, 3]'))

    def test_non_string_returns_none(self):
        self.assertIsNone(self.P(None))
        self.assertIsNone(self.P(42))

    def test_brace_expansion_in_prose_is_skipped(self):
        # Shell brace expansions in the report prose before the record are not JSON.
        for prose in ("Logs are `run/gate{1,2,3}.log`, on the image built for the run.",
                      "That path edits `MatMulTile{5,7}Kernel()`.",
                      "- `artifacts/0093-verify-gt-c{k,a}{1,2,3}.{nsys-rep,sqlite,log}`"):
            with self.subTest(prose=prose):
                self.assertEqual(
                    self.P(prose + '\n\n```json\n{"subagent": "verify", "verdict": "neutral"}\n```'),
                    {"subagent": "verify", "verdict": "neutral"})

    def test_last_object_wins(self):
        self.assertEqual(self.P('An example: {"a": 1}. The record:\n{"b": 2}'), {"b": 2})

    def test_nested_object_is_not_a_candidate(self):
        self.assertEqual(self.P('done\n{"a": {"b": 2}}\n'), {"a": {"b": 2}})


if __name__ == "__main__":
    unittest.main()
