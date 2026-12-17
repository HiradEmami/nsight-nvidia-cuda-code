#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""libexec/nsight-session-helpers, which runs the session helpers of the installed integrations
for bin/nsight and nsight-session-rm alike. tests/test_launcher holds when bin/nsight starts and stops
them; tests/test_session_rm, nsight-session-rm's stop and remove.
"""
import shutil
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


class HelperGating(unittest.TestCase):
    """nsight-session-helpers starts only the integrations the session's host record does not name
    as not set up; stop and remove reach every one, so a config removed since the session started
    still cleans up."""

    def setUp(self):
        import subprocess, tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.home, self.roots = self.base / "home", self.base / "roots"
        for name, marker in (("on", True), ("off", False), ("plain", None)):
            d = self.roots / name / "host"
            d.mkdir(parents=True)
            (d / "session").write_text('#!/bin/sh\necho "$1" >> "%s/%s.log"\n' % (self.base, name))
            (d / "session").chmod(0o755)
            toml = 'name = "%s"\ndescription = "x"\n[host]\nsession = "host/session"\n' % name
            if marker is not None:
                toml += ('[configure]\ncommand = "%s"\nhandler = "host/configure"\n'
                         'configured = "credentials/%s/set.json"\n' % (name, name))
                (d / "configure").write_text("#!/bin/sh\n")
                (d / "configure").chmod(0o755)
            (self.roots / name / "integration.toml").write_text(toml)
        (self.home / "credentials" / "on").mkdir(parents=True)
        (self.home / "credentials" / "on" / "set.json").write_text("{}")

    def record(self, **integrations):
        """The session's host record, as a launch writes it: which integrations are set up."""
        import json
        d = self.home / "sessions" / "sess1"
        d.mkdir(parents=True, exist_ok=True)
        (d / "host.json").write_text(json.dumps({"integrations": integrations}))

    def run_helpers(self, verb, *flags, **env):
        """nsight-session-helpers VERB for sess1, which must exit 0; its stderr."""
        import os, subprocess
        # The source tree's integrations run too (NSIGHT_INTEGRATIONS adds roots): the local one
        # finds no GPU on this host, so it starts no broker.
        return subprocess.run([str(REPO / "libexec" / "nsight-session-helpers"), *flags, verb, "sess1", str(self.base)],
                              check=True, capture_output=True, text=True, timeout=60,
                              env=dict(os.environ, NSIGHT_HOME=str(self.home), NSIGHT_SESSIONS=str(self.home / "sessions"),
                                       NSIGHT_INTEGRATIONS=str(self.roots),
                                       NSIGHT_LOCAL_NVIDIA_SMI=shutil.which("false"), **env)).stderr

    def ran(self, name):
        log = self.base / ("%s.log" % name)
        return log.read_text().split() if log.exists() else []

    def test_start_skips_an_integration_the_record_names_not_set_up(self):
        self.record(on=True, off=False)
        self.run_helpers("start")
        self.assertEqual((self.ran("on"), self.ran("off"), self.ran("plain")),
                         (["start"], [], ["start"]))

    def test_start_follows_the_session_record_not_the_host(self):
        """A record that says the opposite of the host proves which one answered."""
        self.record(on=False, off=True)
        self.run_helpers("start")
        self.assertEqual((self.ran("on"), self.ran("off"), self.ran("plain")),
                         ([], ["start"], ["start"]))

    def test_a_helper_that_fails_is_said_and_the_others_still_run(self):
        (self.roots / "on" / "host" / "session").write_text('#!/bin/sh\nexit 1\n')
        err = self.run_helpers("start")
        self.assertIn("the on session helper 'start' failed; on is unavailable for this session", err)
        self.assertEqual(self.ran("plain"), ["start"])

    def test_the_helpers_bind_in_the_host_only_directory_where_sockets_are_forwarded(self):
        helper = self.roots / "plain" / "host" / "session"
        helper.write_text('#!/bin/sh\necho "$NSIGHT_BROKER_BIND_DIR" >> "%s/bind.log"\n' % self.base)
        self.run_helpers("start", NSIGHT_FORWARD_SOCKETS="1")
        self.run_helpers("start", NSIGHT_FORWARD_SOCKETS="0")
        self.assertEqual((self.base / "bind.log").read_text().splitlines(),
                         [str(self.home / "forward" / "sess1" / "sockets"), ""])

    def test_the_operator_email_helper_runs_with_every_verb(self):
        libexec = self.base / "libexec"
        libexec.mkdir()
        for f in ("nsight-socket-forward", "nsight-hostrec", "nsight-integrations"):
            (libexec / f).symlink_to(REPO / "libexec" / f)
        shutil.copy(REPO / "libexec" / "nsight-session-helpers", libexec)
        (libexec / "nsight-notify-session").write_text(
            '#!/bin/sh\necho "$1" >> "%s/notify.log"\n[ "$1" != remove ]\n' % self.base)
        (libexec / "nsight-notify-session").chmod(0o755)
        import os, subprocess
        errs = [subprocess.run([str(libexec / "nsight-session-helpers"), verb, "sess1"], check=True,
                               capture_output=True, text=True, timeout=60,
                               env=dict(os.environ, NSIGHT_HOME=str(self.home), NSIGHT_INTEGRATIONS=str(self.roots),
                                        NSIGHT_LOCAL_NVIDIA_SMI=shutil.which("false"))).stderr
                for verb in ("start", "stop", "remove")]
        self.assertEqual((self.base / "notify.log").read_text().split(), ["start", "stop", "remove"])
        self.assertIn("the notify session helper 'remove' failed; operator email is unavailable", errs[2])

    def test_stop_reaches_every_integration(self):
        self.run_helpers("stop")
        self.assertEqual((self.ran("on"), self.ran("off"), self.ran("plain")), (["stop"],) * 3)


if __name__ == "__main__":
    unittest.main()
