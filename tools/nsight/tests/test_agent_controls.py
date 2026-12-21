#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The agent's own controls (its hook registrations, CLAUDE.md and role definitions) are Claude
Code's managed configuration in the agent image: /etc/claude-code, which the image leaves
root-owned, never under the agent's ~/.claude.
"""
import json
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DOCKERFILE = REPO / "harness" / "images" / "agent" / "Dockerfile"
MANAGED = "/etc/claude-code"


class AgentControls(unittest.TestCase):
    def setUp(self):
        self.text = DOCKERFILE.read_text()

    def test_the_controls_are_baked_as_managed_configuration(self):
        for src, dst in (("agent/CLAUDE.md", MANAGED + "/CLAUDE.md"),
                         ("agent/settings.json", MANAGED + "/managed-settings.json"),
                         ("agent/subagents/", MANAGED + "/.claude/agents/")):
            self.assertRegex(self.text, r"(?m)^COPY %s\s+%s$" % (re.escape(src), re.escape(dst)))

    def test_nothing_of_nsight_but_the_skills_lands_in_the_agents_claude_dir(self):
        for line in self.text.splitlines():
            if line.startswith("COPY") and "/home/nsight-user/.claude/" in line:
                self.assertIn("/home/nsight-user/.claude/skills/", line)
        self.assertNotIn(MANAGED, " ".join(l for l in self.text.splitlines() if "chown" in l))

    def test_a_user_or_project_setting_cannot_turn_the_roles_hooks_off(self):
        # Claude Code 2.1.295: disableAllHooks: true in ~/.claude/settings.json or the clone's
        # .claude/settings.json leaves managed hooks running but stops the roles' frontmatter Stop
        # hooks (the workflow engine); the managed false wins over both.
        settings = json.loads((REPO / "agent" / "settings.json").read_text())
        self.assertIs(settings.get("disableAllHooks"), False)

    def test_codex_and_the_read_only_guard_read_the_managed_role_definitions(self):
        self.assertIn("codex/build %s/.claude/agents" % MANAGED, self.text.replace("\\\n", " ").replace("  ", " "))
        hook = (REPO / "agent" / "hooks" / "guard-read-only").read_text()
        self.assertIn("'%s/.claude/agents'" % MANAGED, hook)


if __name__ == "__main__":
    unittest.main()
