#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""`nsight configure` is a status view and a list of commands, not a wizard: with no command it shows
what is set up and what to run next; `help` says what each command sets up, the core's and every
installed integration's; a command runs its own handler; an unknown one is a usage error that
lists them.
"""
import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from tests.helpers import load_script

REPO = Path(__file__).resolve().parent.parent
CONFIGURE = REPO / "libexec" / "nsight-configure"
sys.path.insert(0, str(CONFIGURE.parent))
ROOT = os.geteuid() == 0


def load_configure():
    return load_script(CONFIGURE, "nsight_configure")


class Replaced(Exception):
    """What a patched os.execv raises, carrying the program and arguments it was given."""


class Configure(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        demo = self.base / "integrations" / "demo"
        (demo / "host").mkdir(parents=True)
        (demo / "host" / "configure").write_text("#!/bin/sh\necho \"demo handler: $*\"\n")
        (demo / "host" / "configure").chmod(0o755)
        (demo / "integration.toml").write_text(
            'name = "demo"\ndescription = "A demo integration. It does more than one thing."\n'
            '[configure]\ncommand = "demo"\nhandler = "host/configure"\n'
            '[status]\nrun = "host/status"\n')
        status = demo / "host" / "status"
        status.write_text('#!/bin/sh\nprintf \'{"state":"ok","summary":"args:%s"}\' "$*"\n')
        status.chmod(0o755)

    def run_configure(self, *args, stdin=""):
        env = {k: v for k, v in os.environ.items() if not k.startswith("NSIGHT_")}
        env.update(NSIGHT_HOME=str(self.base / "home"),
                   NSIGHT_INTEGRATIONS=str(self.base / "integrations"))
        return subprocess.run([sys.executable, str(CONFIGURE), *args], input=stdin,
                              capture_output=True, text=True, env=env, timeout=60)

    def configure_as_user(self, *args):
        """(exit code, execv's or execve's (program, argv) or None, stdout, stderr) of `nsight configure ARGS`
        run in this process as an ordinary user, so the result does not depend on who runs the
        tests. The command is not run: execv is where it would hand over."""
        module = load_configure()
        env = {"NSIGHT_HOME": str(self.base / "home"), "NSIGHT_INTEGRATIONS": str(self.base / "integrations")}
        out, err = io.StringIO(), io.StringIO()

        def execv(program, argv, env=None):
            raise Replaced(program, argv)

        with mock.patch.dict(os.environ, env), mock.patch.object(module.os, "geteuid", return_value=1000), \
                mock.patch.object(module.os, "execv", execv), mock.patch.object(module.os, "execve", execv), \
                redirect_stdout(out), redirect_stderr(err):
            try:
                code, handed = module.main(list(args)), None
            except Replaced as e:
                code, handed = None, e.args
        return code, handed, out.getvalue(), err.getvalue()

    def test_help_lists_the_cores_commands_and_each_integrations(self):
        for args in (("help",), ("--help",), ("-h",)):
            r = self.run_configure(*args)
            self.assertEqual(r.returncode, 0, (args, r.stderr))
            self.assertIn("usage: nsight configure <command>", r.stdout)
            for name in ("claude", "codex", "notify", "demo"):
                self.assertRegex(r.stdout, r"(?m)^  %s\s+\S" % name)
            self.assertIn("A demo integration.", r.stdout)
            self.assertNotIn("It does more than one thing", r.stdout)  # the first sentence only

    def view(self, *args, ready=None):
        """(code, stdout) of the status view in this process, with the host's own checks fixed."""
        import nsight_status
        module = load_configure()
        env = {"NSIGHT_HOME": str(self.base / "home"), "NSIGHT_INTEGRATIONS": str(self.base / "integrations")}
        host = [nsight_status.Row("Host", "podman", "ok", "podman 5", "")]
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(module.os, "geteuid", return_value=1000), \
                mock.patch.object(nsight_status, "host_rows", return_value=host), \
                redirect_stdout(out), redirect_stderr(err):
            if ready is not None:
                with mock.patch.object(nsight_status, "readiness", return_value=ready):
                    code = module.main(list(args))
            else:
                code = module.main(list(args))
        return code, out.getvalue()

    def test_no_command_shows_the_status_view(self):
        code, out = self.view()
        self.assertEqual(code, 1)  # nothing is set up
        for heading in ("Host: ", "Model providers: ", "Services: optional, "):
            self.assertIn(heading, out)
        self.assertRegex(out, r"(?m)^  demo\s+ok\s+args:$")
        self.assertRegex(out, r"(?m)^  claude\s+not set\s+nsight configure claude$")
        self.assertIn("Not ready: no model provider. Next: nsight configure claude", out)

    def test_the_view_asks_nothing_and_writes_nothing(self):
        self.view()
        self.assertFalse((self.base / "home").exists())

    def test_check_is_not_an_option(self):
        code, _, _, err = self.configure_as_user("--check")
        self.assertEqual(code, 2)
        self.assertIn("unknown option '--check'", err)
        code, _, _, err = self.configure_as_user("--json", "--bogus")
        self.assertEqual(code, 2)
        self.assertIn("unknown option '--bogus'", err)

    def test_json_prints_the_rows(self):
        import json
        code, out = self.view("--json")
        data = json.loads(out)
        self.assertEqual((code, data["ready"]), (1, False))
        self.assertIn("demo", [r["name"] for r in data["rows"]])

    def test_the_exit_code_is_0_when_ready(self):
        self.assertEqual(self.view(ready=(True, "Ready: x."))[0], 0)

    def test_view_flags_do_not_go_with_a_command(self):
        code, handed, _, err = self.configure_as_user("demo", "--json")
        self.assertEqual(code, None)  # a handler's own flags go to it, unchanged
        self.assertEqual(handed[1][1:], ["--json"])
        code, _, _, err = self.configure_as_user("--check", "demo")
        self.assertEqual(code, 2)
        self.assertIn("usage", err)

    @unittest.skipIf(ROOT, "nsight configure refuses to run as root")
    def test_an_integrations_command_runs_its_handler_with_the_rest_of_the_line(self):
        r = self.run_configure("demo", "--flag", "x")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "demo handler: --flag x"))

    def test_an_integrations_command_is_handed_to_its_handler_with_the_rest_of_the_line(self):
        handler = str(self.base / "integrations" / "demo" / "host" / "configure")
        code, handed, _, _ = self.configure_as_user("demo", "--flag", "x")
        self.assertEqual((code, handed), (None, (handler, [handler, "--flag", "x"])))

    def test_claude_and_codex_are_handed_to_nsight_provider(self):
        for agent in ("claude", "codex"):
            code, handed, _, _ = self.configure_as_user(agent, "--preset", "gateway")
            self.assertEqual(code, None)
            program, argv = handed
            self.assertEqual(program, sys.executable)
            self.assertEqual(argv, [sys.executable, str(REPO / "libexec" / "nsight-provider"),
                                    "configure", agent, "--preset", "gateway"])

    def test_notify_is_handed_to_the_cores_handler(self):
        code, handed, _, _ = self.configure_as_user("notify", "--show")
        self.assertEqual((code, handed), (None, (sys.executable, [
            sys.executable, str(REPO / "libexec" / "nsight-notify-configure"), "--show"])))

    def test_the_view_has_an_operator_email_row(self):
        code, out = self.view()
        self.assertRegex(out, r"(?m)^  notify\s+not set\s+.*nsight configure notify")

    def test_an_unknown_command_is_a_usage_error_that_lists_the_commands(self):
        code, handed, _, err = self.configure_as_user("nowhere")
        self.assertEqual((code, handed), (2, None))
        self.assertIn("unknown command 'nowhere'", err)
        self.assertIn("demo", err)

    def test_it_refuses_to_run_as_root_but_still_lists_the_commands(self):
        module = load_configure()
        with mock.patch.object(module.os, "geteuid", return_value=0):
            err, out = io.StringIO(), io.StringIO()
            with redirect_stderr(err), redirect_stdout(out):
                self.assertEqual(module.main(["demo"]), 1)
                self.assertEqual(module.main([]), 1)
                self.assertEqual(module.main(["help"]), 0)
        self.assertIn("do not run as root", err.getvalue())
        self.assertIn("usage: nsight configure", out.getvalue())

    def test_the_old_wizard_is_gone(self):
        text = CONFIGURE.read_text()
        for gone in ("_write_env", "Reconfigure?", "_read_existing"):
            self.assertNotIn(gone, text)


if __name__ == "__main__":
    unittest.main()
