#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for agent/codex/launch, with a fake `codex` on PATH that records how it was run.
"""
import json
import os
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
LAUNCH_SOURCE = (REPO_ROOT / "agent" / "codex" / "launch").read_text()

# What the host writes for the session (`nsight-provider prepare`) and mounts at /etc/nsight/codex.toml.
PROVIDER = """# nsight: model provider
model_provider = "nsight"
model = "some/model"

[model_providers.nsight]
name = "gateway"
base_url = "http://127.0.0.1:8202/v1"
env_key = "NSIGHT_CODEX_KEY"
wire_api = "responses"
"""

FAKE_CODEX = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_CODEX_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
"""


class Launch(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.home = root / "home"
        self.session = root / "session"
        self.log = root / "codex.log"
        bin_dir = root / "bin"
        for d in (self.home / ".codex", self.home / ".claude/skills/nsight-run",
                  self.home / ".claude/skills/operator-skill", self.session / ".claude/skills/operator-skill",
                  self.session / ".nsight", bin_dir):
            d.mkdir(parents=True)
        (bin_dir / "codex").write_text(FAKE_CODEX)
        (bin_dir / "codex").chmod(0o755)
        # launch reads the provider at /etc/nsight/codex.toml: run a copy that reads a temporary file.
        self.provider = root / "codex.toml"
        self.provider.write_text(PROVIDER)
        LAUNCH_COPY = root / "launch"
        LAUNCH_COPY.write_text(LAUNCH_SOURCE.replace("/etc/nsight/codex.toml", str(self.provider)))
        LAUNCH_COPY.chmod(0o755)
        self.launch_path = LAUNCH_COPY
        self.env = dict(os.environ, HOME=str(self.home), FAKE_CODEX_LOG=str(self.log),
                        PATH=f"{bin_dir}:{os.environ['PATH']}")
        self.env.pop("CODEX_HOME", None)

    def tearDown(self):
        self._tmp.cleanup()

    def launch(self, *args):
        r = subprocess.run([str(self.launch_path), *args], cwd=self.session, env=self.env,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(self.log.read_text().splitlines()[-1])

    def user_config(self):
        return (self.home / ".codex" / "config.toml").read_text()

    def test_the_provider_the_host_wrote_leads_the_user_config(self):
        self.launch("start")
        text = self.user_config()
        self.assertTrue(text.startswith(PROVIDER), text)
        config = tomllib.loads(text)
        self.assertEqual((config["model_provider"], config["model"]), ("nsight", "some/model"))
        self.assertEqual(config["model_providers"]["nsight"]["base_url"], "http://127.0.0.1:8202/v1")
        self.assertEqual(len(config["projects"]), 1)  # the trust table follows it

    def test_the_provider_is_not_added_twice(self):
        self.launch("start")
        self.launch("resume")
        self.assertEqual(self.user_config().count("# nsight: model provider"), 1)
        tomllib.loads(self.user_config())

    def test_an_existing_user_config_is_kept_after_the_provider(self):
        (self.home / ".codex" / "config.toml").write_text('[tui]\nnotifications = true\n')
        self.launch("start")
        config = tomllib.loads(self.user_config())
        self.assertEqual(config["tui"], {"notifications": True})
        self.assertEqual(config["model_provider"], "nsight")

    def test_launch_refuses_to_start_without_a_provider(self):
        self.provider.unlink()
        r = subprocess.run([str(self.launch_path), "start"], cwd=self.session, env=self.env,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("no model provider configured; run 'nsight configure codex'", r.stderr)
        self.assertFalse(self.log.exists())

    def test_start_runs_the_orchestrator_with_its_conversations_in_the_clone(self):
        self.assertEqual(self.launch("start"), ["-p", "orchestrator", "Begin."])
        sessions = self.home / ".codex" / "sessions"
        self.assertTrue(sessions.is_symlink())
        self.assertEqual(sessions.resolve(), (self.session / ".nsight/codex/sessions").resolve())

    def test_resume_continues_the_last_conversation_or_starts_one(self):
        self.assertEqual(self.launch("resume"), ["-p", "orchestrator", "Begin."])
        rollout = self.session / ".nsight/codex/sessions/2026/11/10/rollout-x.jsonl"
        rollout.parent.mkdir(parents=True)
        rollout.write_text("{}\n")
        self.assertEqual(self.launch("resume"), ["resume", "--last", "-p", "orchestrator"])

    def test_review_runs_nsight_review_with_hooks_off(self):
        self.assertEqual(self.launch("review"), ["-p", "nsight-review", "-c", "features.hooks=false",
                                                 "Review this session"])
        self.assertFalse((self.session / ".nsight/codex").exists())

    def test_skills_are_linked_and_the_operators_win(self):
        self.launch("start")
        skills = self.home / ".agents" / "skills"
        self.assertEqual(sorted(p.name for p in skills.iterdir()), ["nsight-run", "operator-skill"])
        self.assertEqual((skills / "operator-skill").resolve(),
                         (self.session / ".claude/skills/operator-skill").resolve())

    def test_the_clone_is_trusted_once(self):
        self.launch("start")
        self.launch("resume")
        config = tomllib.loads((self.home / ".codex" / "config.toml").read_text())
        self.assertEqual(config["projects"][str(self.session.resolve())], {"trust_level": "trusted"})

    def test_the_session_and_its_substrate_are_printed_before_codex_starts(self):
        (self.session / ".nsight" / "host.json").write_text(json.dumps({"name": "sharp-bitter-moon"}))
        (self.session / ".nsight" / "session.yaml").write_text(
            "schema: 1\nsubstrate:\n  kind: local\n  gpu: gb10\n")
        env = dict(self.env, PATH=f"{REPO_ROOT / 'agent' / 'hooks'}:{self.env['PATH']}")
        r = subprocess.run([str(self.launch_path), "start"], cwd=self.session, env=env,
                           capture_output=True, text=True)
        self.assertIn("sharp-bitter-moon", r.stdout)
        self.assertIn("local:gb10", r.stdout)
        self.assertIn("detach: ctrl-\\ ctrl-q", r.stdout)

    def test_an_unknown_mode_fails(self):
        r = subprocess.run([str(self.launch_path), "nope"], cwd=self.session, env=self.env,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
