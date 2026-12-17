#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for `_record_integrations` in bin/nsight: before every launch the host records in the
session's host.json ($NSIGHT_HOME/sessions/<name>/host.json) which integrations the operator set
up: each one that names a `configured` file is set up when the file exists. No network.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import bash_functions

REPO = Path(__file__).resolve().parent.parent


class RecordIntegrations(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.home, self.sessions = base / "home", base / "sessions"
        self.nsight = self.sessions / "sess-one" / ".nsight"
        self.nsight.mkdir(parents=True)
        self.host = self.home / "sessions" / "sess-one" / "host.json"
        self.host.parent.mkdir(parents=True)
        self.host.write_text(json.dumps(
            {"name": "sess-one", "mounts": [{"host": "/data", "container": "/data"}]}))
        self.roots = base / "integrations"
        for name in ("alpha", "beta"):
            d = self.roots / name / "host"
            d.mkdir(parents=True)
            (d / "configure").write_text("#!/bin/sh\n")
            (d / "configure").chmod(0o755)
            (self.roots / name / "integration.toml").write_text(
                'name = "%s"\ndescription = "an integration"\n[configure]\ncommand = "%s"\n'
                'handler = "host/configure"\nconfigured = "credentials/%s/settings.json"\n'
                % (name, name, name))
        self.plain = self.roots / "plain"   # names no setup file: not recorded
        self.plain.mkdir()
        (self.plain / "integration.toml").write_text('name = "plain"\ndescription = "no setup"\n')

    def set_up(self, name):
        (self.home / "credentials" / name).mkdir(parents=True, exist_ok=True)
        (self.home / "credentials" / name / "settings.json").write_text("{}")

    def record(self, *configured):
        for name in configured:
            self.set_up(name)
        script = bash_functions("_hostrec", "_record_integrations") + '_record_integrations sess-one\n'
        subprocess.run(["bash", "-c", script], check=True, env={
            "PATH": "%s:/usr/bin:/bin" % Path(sys.executable).parent, "NSIGHT_SESSIONS": str(self.sessions),
            "NSIGHT_HOME": str(self.home), "LIBEXEC_DIR": str(REPO / "libexec"),
            "NSIGHT_INTEGRATIONS": str(self.roots)})
        return json.loads(self.host.read_text())

    def test_an_integration_without_a_marker_is_set_up_when_its_status_says_ok(self):
        for name, state in (("hwok", "ok"), ("hwno", "unavailable")):
            d = self.roots / name / "host"
            d.mkdir(parents=True)
            (d / "status").write_text(
                "#!/bin/sh\necho '{\"state\": \"%s\", \"summary\": \"s\"}'\n" % state)
            (d / "status").chmod(0o755)
            (self.roots / name / "integration.toml").write_text(
                'name = "%s"\ndescription = "hardware"\n[status]\nrun = "host/status"\n' % name)
        meta = self.record()
        self.assertEqual((meta["integrations"]["hwok"], meta["integrations"]["hwno"]), (True, False))

    def test_nothing_set_up(self):
        meta = self.record()
        self.assertEqual(meta["integrations"]["alpha"], False)
        self.assertEqual(meta["integrations"]["beta"], False)
        self.assertNotIn("plain", meta["integrations"])
        self.assertEqual(meta["mounts"], [{"host": "/data", "container": "/data"}])

    def test_a_two_letter_integration_name_survives_the_host_record_reader(self):
        sys.path.insert(0, str(REPO / "libexec"))
        import nsight_hostrec
        rec = {"name": "s1", "integrations": {"ab": True, "alpha": False, "bad name": True, "x": True, "n": "yes"}}
        self.assertEqual(nsight_hostrec.load("s1", rec)["integrations"], {"ab": True, "alpha": False})

    def test_each_one_is_recorded_by_its_own_file(self):
        meta = self.record("alpha")
        self.assertEqual((meta["integrations"]["alpha"], meta["integrations"]["beta"]), (True, False))
        meta = self.record("alpha", "beta")
        self.assertEqual((meta["integrations"]["alpha"], meta["integrations"]["beta"]), (True, True))


if __name__ == "__main__":
    unittest.main()
