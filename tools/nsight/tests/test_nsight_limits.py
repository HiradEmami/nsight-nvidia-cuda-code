#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for agent/hooks/_nsight_limits.py: host_limits (the limits of the host record) and
meter_readings.
"""
import json
import os
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "agent" / "hooks"))
import _nsight_limits as LM  # noqa: E402


class HostLimits(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "clone"
        (self.root / ".nsight").mkdir(parents=True)

    def write(self, text):
        (self.root / ".nsight" / "host.json").write_text(text)

    def test_the_valid_part_of_the_limits(self):
        self.write('{"limits": {"max_cycles": 1, "cost_usd": {"alpha": 12.5, "beta": "7"}}}')
        self.assertEqual(LM.host_limits(self.root),
                         {"max_cycles": 1, "cost_usd": {"alpha": 12.5}})
        for text in ('{"limits": [1, 2]}', '[{"limits": {"max_cycles": 3}}]', 'not json', ''):
            with self.subTest(record=text):
                self.write(text)
                self.assertEqual(LM.host_limits(self.root), {})

    def test_a_missing_or_oversized_record_is_no_limits(self):
        self.assertEqual(LM.host_limits(self.root), {})
        self.write('{"limits": {"max_cycles": 3}, "pad": "%s"}' % ("x" * (64 << 10)))
        self.assertEqual(LM.host_limits(self.root), {})
        (self.root / ".nsight" / "host.json").unlink()
        (self.root / ".nsight" / "host.json").mkdir()
        self.assertEqual(LM.host_limits(self.root), {})

    def test_the_default_root_is_the_git_root(self):
        import subprocess
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.write('{"limits": {"max_cycles": 4}}')
        (self.root / "sub").mkdir()
        cwd = os.getcwd()
        os.chdir(self.root / "sub")
        self.addCleanup(os.chdir, cwd)
        self.assertEqual(LM.host_limits(), {"max_cycles": 4})


def _reading(meter="modal", **kw):
    reading = {"meter": meter, "essential": True, "unit": "usd", "spent": 1.5, "cap": 10.0,
               "coverage": "complete", "as_of": 1700000000.0}
    reading.update(kw)
    return reading


class MeterReadings(unittest.TestCase):
    """meter_readings: each broker's reading, mounted read-only at <clone>/.nsight/meters; a bad
    file is skipped, never trusted, and nothing raises."""

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "clone"
        self.meters = self.root / ".nsight" / "meters"
        self.meters.mkdir(parents=True)

    def write(self, name, value):
        text = value if isinstance(value, str) else json.dumps(value)
        (self.meters / ("%s.json" % name)).write_text(text)

    def test_meter_readings_empty_when_dir_missing(self):
        self.meters.rmdir()
        self.assertEqual(LM.meter_readings(self.root), {})
        (self.root / ".nsight").rmdir()
        self.assertEqual(LM.meter_readings(self.root), {})
        self.assertEqual(LM.meter_readings(Path(self._tmp.name) / "nowhere"), {})

    def test_a_valid_reading_is_read_as_written(self):
        self.write("modal", _reading())
        self.write("other-gpu", _reading("other-gpu", essential=False, cap=None, spent=0,
                                         coverage="partial"))
        found = LM.meter_readings(self.root)
        self.assertEqual(found["modal"], _reading())
        self.assertIsNone(found["other-gpu"]["cap"])
        self.assertIs(found["other-gpu"]["essential"], False)
        self.assertEqual(sorted(found), ["modal", "other-gpu"])

    def test_meter_readings_skips_corrupt_and_oversized_files(self):
        self.write("modal", _reading())
        self.write("garbled", "{not json")
        self.write("listed", "[1, 2]")
        self.write("empty", "")
        self.write("big", _reading("big", pad="x" * (16 << 10)))
        bad = {
            "essential-str": {"essential": "yes"}, "essential-none": {"essential": None},
            "unit": {"unit": "eur"}, "spent-neg": {"spent": -1}, "spent-bool": {"spent": True},
            "spent-str": {"spent": "1"}, "spent-none": {"spent": None},
            "cap-neg": {"cap": -1}, "cap-bool": {"cap": False},
            "cov": {"coverage": "most"}, "as-of": {"as_of": "now"}, "as-of-none": {"as_of": None},
        }
        for name, change in bad.items():
            self.write(name, _reading(name, **change))
        for name, key in (("nokey-spent", "spent"), ("nokey-essential", "essential"),
                          ("nokey-coverage", "coverage"), ("nokey-cap", "cap"),
                          ("nokey-unit", "unit"), ("nokey-as-of", "as_of")):
            r = _reading(name)
            del r[key]
            self.write(name, r)
        # numbers Python's json parses but no reading may hold
        huge = "1" + "0" * 400
        for name, key, raw in (("nan", "spent", "NaN"), ("inf", "spent", "Infinity"),
                               ("ninf", "cap", "-Infinity"), ("huge", "spent", huge),
                               ("huge-cap", "cap", huge), ("asof-nan", "as_of", "NaN")):
            text = json.dumps(_reading(name, **{key: 12345.0})).replace("12345.0", raw)
            self.write(name, text)
        self.assertEqual(LM.meter_readings(self.root), {"modal": _reading()})

    def test_extra_keys_are_ignored_never_rejected(self):
        # A reading carrying keys the reader does not know (reserved, floor_usd) is valid as is.
        old = _reading(reserved=0.25, floor_usd=3.25)
        self.write("modal", old)
        self.write("odd-extras", _reading("odd-extras", reserved=-1, floor_usd="junk", note=None))
        found = LM.meter_readings(self.root)
        self.assertEqual(found, {"modal": old, "odd-extras": _reading(
            "odd-extras", reserved=-1, floor_usd="junk", note=None)})

    def test_the_meter_must_be_a_meter_name_and_the_files_own_name(self):
        self.write("modal", _reading("other"))  # says it is another meter
        self.write("Upper", _reading("Upper"))
        self.write("x", _reading("x"))  # too short a name
        self.write("a" * 33, _reading("a" * 33))
        self.write("nometer", {k: v for k, v in _reading().items() if k != "meter"})
        (self.meters / "ok.txt").write_text(json.dumps(_reading("ok")))
        self.assertEqual(LM.meter_readings(self.root), {})

    def test_a_symlinked_reading_is_skipped(self):
        target = Path(self._tmp.name) / "elsewhere.json"
        target.write_text(json.dumps(_reading()))
        (self.meters / "modal.json").symlink_to(target)
        self.assertEqual(LM.meter_readings(self.root), {})
        (self.meters / "modal.json").unlink()
        (self.meters / "modal.json").mkdir()  # not a regular file either
        self.assertEqual(LM.meter_readings(self.root), {})

    def test_a_symlinked_meters_dir_is_not_followed(self):
        real = Path(self._tmp.name) / "real"
        real.mkdir()
        (real / "modal.json").write_text(json.dumps(_reading()))
        self.meters.rmdir()
        self.meters.symlink_to(real)
        self.assertEqual(LM.meter_readings(self.root), {})

    def test_at_most_sixteen_files_are_read(self):
        for i in range(40):
            name = "m%02d" % i
            self.write(name, _reading(name))
        self.assertEqual(len(LM.meter_readings(self.root)), 16)

    def test_the_default_root_is_the_git_root(self):
        import subprocess
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.write("modal", _reading())
        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)
        self.assertEqual(LM.meter_readings(), {"modal": _reading()})


if __name__ == "__main__":
    unittest.main()
