#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""completions/nsight.bash: what `nsight ... <TAB>` offers, asked of the real completion function in a bash
that has not loaded bash-completion (the script falls back to its own word handling).
"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import load_script

COMPLETION = Path(__file__).resolve().parent.parent / "completions" / "nsight.bash"


class Completions(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        demo = Path(self._tmp.name) / "integrations" / "demo"
        (demo / "host").mkdir(parents=True)
        (demo / "host" / "configure").write_text("#!/bin/sh\n")
        (demo / "host" / "configure").chmod(0o755)
        (demo / "integration.toml").write_text(
            'name = "demo"\ndescription = "x"\n[configure]\ncommand = "demo"\n'
            'handler = "host/configure"\nflags = ["--host", "--secret-stdin", "--no-check"]\n'
            '[meter]\nname = "demometer"\n[broker]\nstate = "demo/sessions"\n[substrate]\nkind = "demo"\n')

    def offered(self, *words, libexec=None):
        """The completions for the command line WORDS (the last one is what is being completed).
        LIBEXEC replaces the libexec directory the completion calls its helpers in."""
        script = 'source "$1"; shift; COMP_WORDS=("$@"); COMP_CWORD=$(( $# - 1 )); _nsight; printf "%s\\n" "${COMPREPLY[@]}"'
        out = subprocess.run(["bash", "-c", script, "_", str(COMPLETION), *words], capture_output=True, text=True,
                             timeout=30, env={"PATH": "%s:/usr/bin:/bin" % Path(sys.executable).parent, "HOME": self._tmp.name,
                                              "NSIGHT_LIBEXEC": str(libexec or COMPLETION.parent.parent / "libexec"),
                                              "NSIGHT_INTEGRATIONS": str(Path(self._tmp.name) / "integrations"),
                                              "NSIGHT_HOME": self._tmp.name, "NSIGHT_SESSIONS": self._tmp.name})
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout.split()

    def test_configure_offers_its_subcommands(self):
        offered = self.offered("nsight", "configure", "")
        self.assertEqual(offered, sorted(offered))
        self.assertTrue({"claude", "codex", "notify", "demo", "help"} <= set(offered), offered)
        self.assertEqual(self.offered("nsight", "configure", "--"), ["--json", "--help"])
        self.assertEqual(self.offered("nsight", "configure", "demo", "--"),
                         ["--host", "--secret-stdin", "--no-check", "--help"])
        self.assertEqual(self.offered("nsight", "configure", "d"), ["demo"])

    def test_configure_subcommands_complete_their_flags_while_they_are_typed(self):
        # A partial flag completes to the subcommand's matching flags, not --help alone.
        self.assertEqual(self.offered("nsight", "configure", "demo", "--s"), ["--secret-stdin"])
        self.assertEqual(self.offered("nsight", "configure", "claude", "--p"), ["--preset"])
        self.assertEqual(self.offered("nsight", "configure", "codex", "--c"), ["--credential"])

    def test_preset_names_complete_after_preset(self):
        claude = self.offered("nsight", "configure", "claude", "--preset", "")
        self.assertTrue({"anthropic", "openrouter"} <= set(claude), claude)
        self.assertEqual(self.offered("nsight", "configure", "claude", "--preset", "an"), ["anthropic"])
        codex = self.offered("nsight", "configure", "codex", "--preset", "")
        self.assertTrue({"chatgpt", "openai"} <= set(codex), codex)
        self.assertNotIn("anthropic", codex)

    def test_notify_offers_exactly_the_flags_its_handler_takes(self):
        libexec = COMPLETION.parent.parent / "libexec"
        sys.path.insert(0, str(libexec))
        self.addCleanup(sys.path.remove, str(libexec))
        handler = load_script(libexec / "nsight-notify-configure", "nsight_notify_configure")
        takes = set(handler.VALUE_FLAGS) | {"--secret-stdin", "--no-check", "--test", "--show",
                                            "--no-login", "--help"}
        self.assertEqual(set(self.offered("nsight", "configure", "notify", "")), takes)

    def test_configure_subcommands_list_all_their_flags(self):
        self.assertEqual(self.offered("nsight", "configure", "demo", ""),
                         ["--host", "--secret-stdin", "--no-check", "--help"])

    def test_every_configure_level_offers_help(self):
        self.assertEqual(self.offered("nsight", "configure", "--h"), ["--help"])
        self.assertEqual(self.offered("nsight", "configure", "demo", "--he"), ["--help"])

    def test_session_resume_offers_headless_after_the_name(self):
        self.assertEqual(self.offered("nsight", "session", "resume", "some-session", ""), ["--headless", "--help"])
        self.assertEqual(self.offered("nsight", "session", "resume", "some-session", "--h"), ["--headless", "--help"])

    def test_session_create_still_offers_headless(self):
        self.assertEqual(self.offered("nsight", "session", "create", "--h"), ["--headless", "--help"])

    def test_session_ls_offers_each_flag_once(self):
        self.assertEqual(self.offered("nsight", "session", "ls", ""), ["--running", "--limit", "--help"])
        self.assertEqual(self.offered("nsight", "session", "ls", "--running", "--"), ["--limit", "--help"])
        self.assertEqual(self.offered("nsight", "session", "ls", "--limit", ""), [])
        self.assertEqual(self.offered("nsight", "session", "ls", "--limit", "3", "--r"), ["--running"])

    def test_other_verbs_still_offer_only_help_for_a_dash(self):
        self.assertEqual(self.offered("nsight", "skill", "list", "--"), ["--help"])

    def host_tools(self):
        """A libexec holding only nsight-session-config, as an installed host has it."""
        d = Path(self._tmp.name) / "libexec"
        d.mkdir(exist_ok=True)
        link = d / "nsight-session-config"
        if not link.exists():
            link.symlink_to(COMPLETION.parent.parent / "agent" / "hooks" / "nsight-session-config")
        return d

    def test_config_set_offers_one_cap_field_per_meter_never_the_placeholder(self):
        offered = self.offered("nsight", "session", "config", "s1", "set", "limits.cost_usd.",
                               libexec=self.host_tools())
        self.assertTrue({"limits.cost_usd.inference", "limits.cost_usd.demometer"} <= set(offered), offered)
        for word in self.offered("nsight", "session", "config", "s1", "set", "", libexec=self.host_tools()):
            self.assertNotIn("<", word)
        self.assertEqual(self.offered("nsight", "session", "config", "s1", "unset", "limits.m",
                                      libexec=self.host_tools()), ["limits.max_cycles"])

    def test_cost_budget_offers_each_meter_with_an_equals_sign(self):
        offered = self.offered("nsight", "session", "create", "x", "--cost-budget", "",
                               libexec=self.host_tools())
        self.assertTrue({"inference=", "demometer="} <= set(offered), offered)
        self.assertEqual(self.offered("nsight", "session", "create", "x", "--cost-budget", "inf",
                                      libexec=self.host_tools()), ["inference="])

    def test_repeatable_create_flags_are_offered_again(self):
        line = ("nsight", "session", "create", "x", "--cost-budget", "inference=5", "--mount", "/d",
                "--alias", "a1", "--")
        offered = self.offered(*line)
        self.assertTrue({"--cost-budget", "--mount"} <= set(offered), offered)
        self.assertNotIn("--alias", offered)


if __name__ == "__main__":
    unittest.main()
