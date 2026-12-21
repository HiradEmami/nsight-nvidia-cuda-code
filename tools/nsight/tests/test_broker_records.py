#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""nsightbrokers.records: where a broker's job records are (state_dir/jobs/jNNNN.json), read
tolerantly; and the Broker's atomic save of one.

Run: uv run python -m unittest tests.test_broker_records
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "libexec"))
from nsightbrokers import records  # noqa: E402

RECORD = {"summary": {"outcome": "ok", "exit_code": 0}, "id": "j0001", "a": [1, 2]}
TEXT = json.dumps(RECORD, indent=2, sort_keys=True)
NOT_IDS = (None, 1, 1.5, True, ["j0001"], ("j0001",), {"j0001": 1}, "", "j1", "j001",
           "J0001", "x0001", "j0001\n", "\nj0001", " j0001", "j0001.json", "../j0001",
           "jobs/j0001", "j0001/", "j00a1")


class Store(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = Path(self._tmp.name).resolve() / "state"
        self.jobs = self.state / "jobs"
        self.jobs.mkdir(parents=True)

    def put(self, name, text):
        (self.jobs / name).write_text(text)

    # -- where -----------------------------------------------------------------------

    def test_the_path_of_a_record(self):
        self.assertEqual(records.record_path(self.state, "j0042"), self.jobs / "j0042.json")

    def test_the_record_paths_are_the_j_star_json_files_sorted(self):
        for name in ("j0002.json", "j0010.json", "j0001.json", "jfoo.json", "j12.json",
                     "x0001.json", "j0003.log", ".j0004.json.tmp", "j0005.json.tmp"):
            self.put(name, "{}")
        (self.jobs / "j0006.json").mkdir()
        self.assertEqual([p.name for p in records.record_paths(self.state)],
                         ["j0001.json", "j0002.json", "j0006.json", "j0010.json",
                          "j12.json", "jfoo.json"])

    def test_no_records_dir_is_no_records(self):
        self.assertEqual(records.record_paths(self.state / "nowhere"), [])

    def test_the_id_rule_is_the_wire_one(self):
        import nsight_jobs
        self.assertIs(records.JOB_ID_RE, nsight_jobs.JOB_ID_RE)
        self.assertEqual((records.JOB_ID_RE.pattern, records.JOB_ID_RE.flags),
                         (r"^j\d{4,}$", 32))  # re.UNICODE only: as re.fullmatch(r"...")

    # -- load --------------------------------------------------------------------------

    def test_a_load_read_a_record(self):
        self.put("j0001.json", TEXT)
        for load in (records.load_tolerant,):
            with self.subTest(load=load.__name__):
                self.assertEqual(load(self.state, "j0001"), RECORD)

    def test_a_load_return_any_json_value_as_it_is(self):
        for text, value in (("null", None), ("[1]", [1]), ('"s"', "s"), ("3", 3),
                            ('{"summary": null}', {"summary": None})):
            self.put("j0001.json", text)
            for load in (records.load_tolerant,):
                with self.subTest(load=load.__name__, text=text):
                    self.assertEqual(load(self.state, "j0001"), value)

    def test_a_load_answer_none_for_a_missing_record(self):
        for load in (records.load_tolerant,):
            with self.subTest(load=load.__name__):
                self.assertIsNone(load(self.state, "j0001"))
                self.assertIsNone(load(self.state / "nowhere", "j0001"))

    def test_a_load_answer_none_for_what_is_not_a_job_id_without_reading(self):
        self.put("j1.json", TEXT)
        self.put("x0001.json", TEXT)
        for load in (records.load_tolerant,):
            for job_id in NOT_IDS:
                with self.subTest(load=load.__name__, job_id=job_id), \
                        mock.patch.object(Path, "read_text",
                                          side_effect=AssertionError("read")), \
                        mock.patch.object(Path, "exists",
                                          side_effect=AssertionError("looked")):
                    self.assertIsNone(load(self.state, job_id))

    def test_long_and_unicode_digit_ids_are_ids(self):
        self.put("j000001.json", "1")
        self.put("j٠٠٠١.json", "2")
        for load in (records.load_tolerant,):
            with self.subTest(load=load.__name__):
                self.assertEqual(load(self.state, "j000001"), 1)
                self.assertEqual(load(self.state, "j٠٠٠١"), 2)

    def test_load_tolerant_answers_none_for_a_garbled_record(self):
        for text in ("", "{", "not json", '{"a": 1}x', "\xff"):
            self.put("j0001.json", text)
            with self.subTest(text=text):
                self.assertIsNone(records.load_tolerant(self.state, "j0001"))

    def test_load_tolerant_answers_none_for_an_unreadable_record(self):
        (self.jobs / "j0001.json").mkdir()
        self.assertIsNone(records.load_tolerant(self.state, "j0001"))
        bad = self.jobs / "j0002.json"
        bad.write_bytes(b'{"a": "\xff\xfe"}')
        self.assertIsNone(records.load_tolerant(self.state, "j0002"))






class BrokerChoice(unittest.TestCase):
    """The Broker, on every substrate, saves atomically and loads tolerantly. Its save/load is
    called unbound, on a bare object holding only state_dir."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name).resolve() / "state"
        self.jobs = self.state / "jobs"
        self.jobs.mkdir(parents=True)
        self.obj = type("B", (), {"state_dir": self.state})()
        from nsightbrokers.broker import Broker
        self.broker = Broker

    def save(self, record):
        self.broker.save(self.obj, "j0001", record)

    def test_a_save_writes_the_record_alone(self):
        self.save(RECORD)
        self.assertEqual((self.jobs / "j0001.json").read_text(), TEXT)
        self.assertEqual(sorted(os.listdir(self.jobs)), ["j0001.json"])

    def test_a_save_replaces_a_record(self):
        (self.jobs / "j0001.json").write_text("x" * 10000)
        self.save(RECORD)
        self.assertEqual((self.jobs / "j0001.json").read_text(), TEXT)

    def test_a_save_leaves_the_old_record_whole_when_the_write_fails(self):
        (self.jobs / "j0001.json").write_text("old")
        with self.assertRaises(TypeError):
            self.save({"x": object()})
        self.assertEqual((self.jobs / "j0001.json").read_text(), "old")
        self.assertEqual(sorted(os.listdir(self.jobs)), ["j0001.json"])

    def test_a_save_replaces_a_link_at_the_record_not_its_target(self):
        target = self.state / "target"
        target.write_text("keep")
        os.symlink(target, self.jobs / "j0001.json")
        self.save(RECORD)
        self.assertEqual(target.read_text(), "keep")
        self.assertFalse((self.jobs / "j0001.json").is_symlink())
        self.assertEqual((self.jobs / "j0001.json").read_text(), TEXT)

    def test_a_garbled_or_odd_record_loads_as_none(self):
        (self.jobs / "j0001.json").write_text("{")
        for job_id in ("j0001", "j0002", "j1", 7):
            self.assertIsNone(self.broker.load(self.obj, job_id))


if __name__ == "__main__":
    unittest.main()
