#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every writer of the event log makes events the schema accepts (agent/hooks/_nsight_events.py):
the hooks through new_event, and nsight-session-config, which also runs on the host without
pydantic, through its own writer. The ledger's readers keep a line by the stdlib check
(_nsight_session_config.is_event), which gives the schema's verdict on every line.

Run:  uv run python -m unittest tests.test_nsight_events -v
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "agent" / "hooks"))
import _nsight_events  # noqa: E402
import _nsight_session_config as sc  # noqa: E402


class Writers(unittest.TestCase):
    def test_nsight_session_configs_events_are_events(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".nsight").mkdir()
            sc._append(root, "config", {"config_hash": "abc", "set": {"commands.gate": "true"}},
                       ["    config: commands.gate set"])
            [line] = (root / ".nsight" / "events.jsonl").read_text().splitlines()
        self.assertIsNone(_nsight_events.problem(json.loads(line)))

    def test_every_event_of_a_long_session_log_is_an_event(self):
        events = [json.loads(line) for line in
                  (REPO / "tests" / "fixtures" / "long-session-events.jsonl").read_text().splitlines()]
        self.assertEqual([e.get("id") for e in events if _nsight_events.problem(e)], [])


GOOD = {"id": "0123abcd", "ts": "2026-01-01T00:00:00Z", "role": "seed", "outcome": {},
        "summary": ["    seeded"], "agent_id": "a1", "summary_pointer": ".nsight/summaries/0001-x.md"}


def _without(key):
    return {k: v for k, v in GOOD.items() if k != key}


CASES = [
    GOOD, _without("agent_id"), _without("summary_pointer"), dict(GOOD, agent_id=None),
    dict(GOOD, summary=[]), dict(GOOD, outcome={"x": [1, {"y": None}]}),
    *[_without(k) for k in ("id", "ts", "role", "outcome", "summary")],
    dict(GOOD, extra=1), dict(GOOD, id="0123ABCD"), dict(GOOD, id="0123abc"),
    dict(GOOD, id="0123abcd\n"), dict(GOOD, id=12345678), dict(GOOD, ts="t0"),
    dict(GOOD, ts="2026-01-01T00:00:00Z\n"), dict(GOOD, ts="2026-01-01 00:00:00Z"),
    dict(GOOD, role=""), dict(GOOD, role=5), dict(GOOD, role=None), dict(GOOD, outcome=None),
    dict(GOOD, outcome=[]), dict(GOOD, summary="x"), dict(GOOD, summary=[1]),
    dict(GOOD, summary=None), dict(GOOD, agent_id=""), dict(GOOD, agent_id=["a"]),
    dict(GOOD, agent_id=5), dict(GOOD, summary_pointer=""), dict(GOOD, summary_pointer=1),
    5, "x", [GOOD], None,
]


class OneLineRule(unittest.TestCase):
    def test_the_stdlib_check_gives_the_schemas_verdict(self):
        for value in CASES:
            with self.subTest(value=value):
                self.assertEqual(sc.is_event(value), _nsight_events.problem(value) is None)

    def test_both_readers_keep_the_same_lines(self):
        import _nsight_fold
        lines = [json.dumps(v) for v in CASES] + ["{truncated", "", "  "]
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".nsight").mkdir()
            (root / ".nsight" / "events.jsonl").write_text("".join(l + "\n" for l in lines))
            kept = [v for v in CASES if _nsight_events.problem(v) is None]
            self.assertEqual(sc.read_ledger(root), kept)
            self.assertEqual(_nsight_fold.read_events(root), kept)

    def test_a_bare_seed_line_freezes_nothing_and_a_bare_config_line_records_no_hash(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".nsight").mkdir()
            (root / ".nsight" / "events.jsonl").write_text(
                '{"role": "seed"}\n{"role": "config", "outcome": {"config_hash": "abc"}}\n')
            events = sc.read_ledger(root)
        self.assertFalse(sc.seeded(events))
        self.assertIsNone(sc.recorded_hash(events))


if __name__ == "__main__":
    unittest.main()
