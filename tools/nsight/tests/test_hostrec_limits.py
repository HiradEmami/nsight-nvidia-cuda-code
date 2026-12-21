#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the operator limits in the host record ($NSIGHT_HOME/sessions/<name>/host.json):
nsight_hostrec.load()/limits() validate them, set_limit()/unset_limit() rewrite the file in place.
No network.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "libexec"))
import nsight_hostrec  # noqa: E402


class HostrecLimits(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name) / "home"
        self.host = self.home / "sessions" / "s1x" / "host.json"
        self.host.parent.mkdir(parents=True)
        env = mock_env(NSIGHT_HOME=str(self.home))
        self.addCleanup(env.restore)
        self.write({"name": "s1x"})

    def write(self, rec):
        self.host.write_text(json.dumps(rec))

    def test_valid_limits_load(self):
        self.write({"name": "s1x", "limits": {"max_cycles": 3, "cost_usd": {"alpha": 12.5, "beta": 7}}})
        rec = nsight_hostrec.load("s1x")
        self.assertEqual(rec["limits"], {"max_cycles": 3, "cost_usd": {"alpha": 12.5, "beta": 7.0}})
        self.assertEqual(rec["limit_errors"], [])
        self.assertEqual(nsight_hostrec.limits("s1x"), rec["limits"])

    def test_no_limits(self):
        self.assertEqual(nsight_hostrec.limits("s1x"), {})
        self.assertEqual(nsight_hostrec.load("s1x")["limit_errors"], [])

    def test_zero_cost_cap_is_a_cap(self):
        self.write({"name": "s1x", "limits": {"cost_usd": {"alpha": 0}}})
        self.assertEqual(nsight_hostrec.limits("s1x"), {"cost_usd": {"alpha": 0.0}})

    def test_bad_values_are_left_out_with_a_reason(self):
        for bad in (True, float("nan"), float("inf"), -1, "5", 1e9, None, 10**400, -10**400):
            self.write({"name": "s1x", "limits": {"cost_usd": {"alpha": bad, "beta": 1}}})
            rec = nsight_hostrec.load("s1x")
            self.assertEqual(rec["limits"], {"cost_usd": {"beta": 1.0}}, bad)
            self.assertEqual(len(rec["limit_errors"]), 1, bad)
            self.assertIn("alpha", rec["limit_errors"][0])
        for bad in (True, 0, -2, 1.5, "3", float("nan")):
            self.write({"name": "s1x", "limits": {"max_cycles": bad}})
            rec = nsight_hostrec.load("s1x")
            self.assertNotIn("max_cycles", rec["limits"], bad)
            self.assertEqual(len(rec["limit_errors"]), 1, bad)
        self.write({"name": "s1x", "limits": {"cost_usd": {"Bad Name": 1, "ok": 2, "x\n": 1}}})
        rec = nsight_hostrec.load("s1x")
        self.assertEqual(rec["limits"], {"cost_usd": {"ok": 2.0}})
        self.assertEqual(len(rec["limit_errors"]), 2)
        self.write({"name": "s1x", "limits": ["x"], "other": 1})
        self.assertEqual(len(nsight_hostrec.load("s1x")["limit_errors"]), 1)

    def test_set_limit_writes_in_place_same_inode(self):
        self.write({"name": "s1x", "alias": "abc"})
        fd = os.open(self.host, os.O_RDONLY)   # a mount sees the inode
        self.addCleanup(os.close, fd)
        before = os.fstat(fd).st_ino
        nsight_hostrec.set_limit("s1x", "max_cycles", 4)
        nsight_hostrec.set_limit("s1x", "cost_usd.alpha", 0)
        self.assertEqual(os.stat(self.host).st_ino, before)
        self.assertEqual(json.loads(os.pread(fd, 65536, 0)),
                         {"name": "s1x", "alias": "abc",
                          "limits": {"max_cycles": 4, "cost_usd": {"alpha": 0}}})
        self.assertEqual(nsight_hostrec.limits("s1x"), {"max_cycles": 4, "cost_usd": {"alpha": 0.0}})
        # a shorter rewrite leaves no tail of the old bytes
        nsight_hostrec.unset_limit("s1x", "cost_usd.alpha")
        self.assertEqual(json.loads(os.pread(fd, 65536, 0))["limits"], {"max_cycles": 4})

    def test_set_limit_refuses_bad_input(self):
        for key, value in (("max_cycles", 0), ("max_cycles", True), ("cost_usd.alpha", -1),
                           ("cost_usd.alpha", float("nan")), ("cost_usd.Bad", 1), ("other", 1),
                           ("cost_usd.", 1)):
            with self.assertRaises((nsight_hostrec.Refused, ValueError), msg=(key, value)):
                nsight_hostrec.set_limit("s1x", key, value)
        self.assertEqual(json.loads(self.host.read_text()), {"name": "s1x"})

    def test_unset_limit(self):
        self.write({"name": "s1x", "limits": {"max_cycles": 2, "cost_usd": {"alpha": 1, "beta": 2}}})
        nsight_hostrec.unset_limit("s1x", "cost_usd.alpha")
        self.assertEqual(nsight_hostrec.limits("s1x"), {"max_cycles": 2, "cost_usd": {"beta": 2.0}})
        nsight_hostrec.unset_limit("s1x", "cost_usd.beta")
        self.assertEqual(nsight_hostrec.limits("s1x"), {"max_cycles": 2})
        nsight_hostrec.unset_limit("s1x", "max_cycles")
        self.assertEqual(nsight_hostrec.limits("s1x"), {})
        nsight_hostrec.unset_limit("s1x", "max_cycles")   # already unset: fine

    def test_record_over_RECORD_MAX_is_refused_as_before(self):
        self.write({"name": "s1x", "pad": "x" * nsight_hostrec.RECORD_MAX})
        self.assertEqual(nsight_hostrec.limits("s1x"), {})
        with self.assertRaises(nsight_hostrec.Refused):
            nsight_hostrec.set_limit("s1x", "max_cycles", 2)
        with self.assertRaises(nsight_hostrec.Refused):
            nsight_hostrec.unset_limit("s1x", "max_cycles")
        self.assertGreater(self.host.stat().st_size, nsight_hostrec.RECORD_MAX)

    def test_missing_record_is_refused(self):
        self.host.unlink()
        with self.assertRaises(nsight_hostrec.Refused):
            nsight_hostrec.set_limit("s1x", "max_cycles", 2)

    def test_a_huge_integer_is_out_of_range_not_a_crash(self):
        self.write({"name": "s1x", "limits": {"max_cycles": 3}})
        self.host.write_text('{"name": "s1x", "limits": {"cost_usd": {"alpha": %s}}}' % ("9" + "0" * 400))
        rec = nsight_hostrec.load("s1x")
        self.assertEqual(rec["limits"], {})
        self.assertEqual(len(rec["limit_errors"]), 1)


class mock_env:
    """Set environment variables; restore() puts them back."""
    def __init__(self, **kv):
        self.old = {k: os.environ.get(k) for k in kv}
        os.environ.update(kv)

    def restore(self):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
