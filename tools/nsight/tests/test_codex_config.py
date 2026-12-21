#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for agent/codex: the Codex config registers the hooks Claude's settings.json and role
frontmatter register, and agent/codex/build turns the role definitions into Codex's agents,
profiles and AGENTS.md.
"""
import json
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENT = REPO_ROOT / "agent"
CODEX = AGENT / "codex"
HOOKS = "/usr/local/libexec/nsight/hooks/"

# Claude-only hooks: background-task notifications, permission prompts and a turn that ends on
# an API error, which Codex has no counterpart for.
CLAUDE_ONLY = {"task-notification", "deny-subagent-prompt", "notify-stop-failure"}
# Codex-only hooks: Codex subagents keep every tool, so read-only roles are held to it here.
CODEX_ONLY = {"guard-read-only"}
# Tools as each backend names them in the hook payload: the ones that dispatch or resume a role,
# and ones that must pass.
CLAUDE_DISPATCH, CLAUDE_OTHER = {"Agent", "SendMessage"}, {"Bash", "Read", "TaskStop"}
CODEX_DISPATCH = {"collaborationspawn_agent", "collaborationfollowup_task",
                  "collaborationsend_message"}
CODEX_OTHER = {"collaborationwait_agent", "collaborationclose_agent", "Bash", "apply_patch"}


def commands(groups):
    """{(matcher, hook name)} of a hook event's groups."""
    return {(g.get("matcher", ""), h["command"].removeprefix(HOOKS))
            for g in groups for h in g["hooks"]}


def roles_matched(matcher):
    """The role names a matcher names, as a set: 'a|b' and '^(a|b)$' alike."""
    return set(re.sub(r"[\^$()]", "", matcher).split("|")) if matcher else {""}


def by_role(pairs):
    """{role: {hook names}} from (matcher, hook) pairs."""
    out = {}
    for matcher, hook in pairs:
        for role in roles_matched(matcher):
            out.setdefault(role, set()).add(hook)
    return out


def frontmatter(path):
    text = path.read_text()
    return text.split("\n---\n", 1)[0]


class CodexHooks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.codex = tomllib.loads((CODEX / "config.toml").read_text())["hooks"]
        cls.claude = json.loads((AGENT / "settings.json").read_text())["hooks"]

    def test_codex_sends_no_analytics_from_the_pod(self):
        # Side traffic would go to hosts the pod's allowlist does not carry (and, on a ChatGPT login,
        # to paths the credential proxy does not serve).
        config = tomllib.loads((CODEX / "config.toml").read_text())
        self.assertEqual(config["analytics"], {"enabled": False})

    def test_the_footer_shows_the_model_with_its_reasoning_effort(self):
        # Items are Codex's own (0.167, the version the image pins, lists model-with-reasoning); an
        # identifier it does not know is dropped, so the item must be one it has.
        config = tomllib.loads((CODEX / "config.toml").read_text())
        self.assertIn("model-with-reasoning", config["tui"]["status_line"])
        self.assertEqual(config["model_reasoning_effort"], "medium")

    def test_the_baked_config_names_no_provider(self):
        text = (CODEX / "config.toml").read_text()
        config = tomllib.loads(text)
        for key in ("model", "model_provider", "model_providers", "model_context_window"):
            self.assertNotIn(key, config)
        self.assertNotIn("nvidia", json.dumps(config).lower())

    def test_every_hook_is_registered_for_both_or_named_as_one_backends(self):
        claude = {h for groups in self.claude.values() for _, h in commands(groups)}
        codex = {h for groups in self.codex.values() for _, h in commands(groups)}
        stops = {m for p in (AGENT / "subagents").glob("*.md")
                 for m in re.findall(r"hooks/(stop-[\w-]+)", frontmatter(p))}
        self.assertEqual((claude | stops) - CLAUDE_ONLY, codex - CODEX_ONLY)

    def test_each_role_starts_with_the_same_hooks(self):
        self.assertEqual(by_role(commands(self.claude["SubagentStart"])),
                         by_role(commands(self.codex["SubagentStart"])))

    def test_session_start_injects_the_same(self):
        self.assertEqual(by_role(commands(self.claude["SessionStart"])),
                         by_role(commands(self.codex["SessionStart"])))

    def test_each_roles_stop_hook_is_its_subagent_stop(self):
        stops = {}
        for path in (AGENT / "subagents").glob("*.md"):
            for hook in re.findall(r"hooks/(stop-[\w-]+)", frontmatter(path)):
                stops[path.stem] = hook
        orchestrator = stops.pop("orchestrator")
        self.assertEqual({role: {hook} for role, hook in stops.items()},
                         by_role(commands(self.codex["SubagentStop"])))
        self.assertEqual(commands(self.codex["Stop"]),
                         {("", orchestrator)})

    def test_tool_guards_see_codex_edits(self):
        pre = commands(self.codex["PreToolUse"])
        guarded = {hook for matcher, hook in pre if re.fullmatch(matcher, "apply_patch")}
        self.assertEqual(guarded, {"guard-session-config", "guard-read-only"})

    def matchers(self, groups, hook):
        return [g.get("matcher", "") for g in groups for h in g["hooks"]
                if h["command"] == HOOKS + hook]

    def test_the_dispatch_guard_matches_each_backends_dispatch_tools(self):
        # The one deliberate matcher difference in PreToolUse: each backend's own tool names.
        claude = self.matchers(self.claude["PreToolUse"], "guard-cost-dispatch")
        codex = self.matchers(self.codex["PreToolUse"], "guard-cost-dispatch")
        self.assertEqual(len(claude), 1)
        self.assertEqual(len(codex), 1)
        self.assertEqual(set(claude[0].split("|")), CLAUDE_DISPATCH)
        self.assertFalse(CLAUDE_OTHER & set(claude[0].split("|")))
        for tool in CODEX_DISPATCH:
            self.assertTrue(re.search(codex[0], tool), tool)
        for tool in CODEX_OTHER:
            self.assertFalse(re.search(codex[0], tool), tool)

    def test_the_ledger_nudge_is_claudes_pre_and_codexs_post_shell_hook(self):
        # Codex does not deliver a PreToolUse hook's additionalContext: the nudge follows the
        # shell call there. Codex has no Read or Grep: files are read through the shell.
        claude = self.matchers(self.claude["PreToolUse"], "nudge-ledger-read")
        self.assertEqual(len(claude), 1)
        self.assertIn("Bash", claude[0].split("|"))
        self.assertNotIn("PostToolUse", self.claude)
        self.assertEqual(self.matchers(self.codex["PreToolUse"], "nudge-ledger-read"), [])
        codex = self.matchers(self.codex["PostToolUse"], "nudge-ledger-read")
        self.assertEqual(len(codex), 1)
        self.assertTrue(re.search(codex[0], "Bash"))
        for tool in CODEX_DISPATCH | CODEX_OTHER - {"Bash"}:
            self.assertFalse(re.search(codex[0], tool), tool)

    def test_every_hook_exists(self):
        for groups in self.codex.values():
            for _, hook in commands(groups):
                self.assertTrue((AGENT / "hooks" / hook).is_file(), hook)


class Build(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.home = Path(cls._tmp.name)
        subprocess.run([sys.executable, str(CODEX / "build"), str(AGENT / "subagents"),
                        str(AGENT / "CLAUDE.md"), str(CODEX / "tools.md"), str(cls.home)],
                       check=True)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_every_role_but_the_orchestrator_is_an_agent(self):
        roles = {p.stem for p in (AGENT / "subagents").glob("*.md")} - {"orchestrator"}
        self.assertEqual({p.stem for p in (self.home / "agents").glob("*.toml")}, roles)
        for role in roles:
            agent = tomllib.loads((self.home / "agents" / f"{role}.toml").read_text())
            body = (AGENT / "subagents" / f"{role}.md").read_text().split("\n---\n", 1)[1]
            self.assertEqual(agent["name"], role)
            self.assertTrue(agent["description"])
            self.assertEqual(agent["developer_instructions"], body.strip() + "\n")

    def test_the_claude_model_sets_the_effort(self):
        effort = {"opus": "high", "sonnet": "high", "haiku": "low"}
        for role in ("propose", "apply", "nsight-notify"):
            model = re.search(r"^model: (\w+)$", frontmatter(AGENT / "subagents" / f"{role}.md"),
                              re.M)[1]
            agent = tomllib.loads((self.home / "agents" / f"{role}.toml").read_text())
            self.assertEqual(agent["model_reasoning_effort"], effort[model], role)

    def test_the_main_thread_profiles(self):
        for profile in ("orchestrator", "nsight-review"):
            config = tomllib.loads((self.home / f"{profile}.config.toml").read_text())
            self.assertIn("developer_instructions", config)
            self.assertNotIn("name", config)
        orchestrator = tomllib.loads((self.home / "orchestrator.config.toml").read_text())
        self.assertIn("You are the Nsight AI Agent orchestrator", orchestrator["developer_instructions"])

    def test_agents_md_is_claude_md_and_the_codex_notes(self):
        text = (self.home / "AGENTS.md").read_text()
        self.assertTrue(text.startswith((AGENT / "CLAUDE.md").read_text().rstrip("\n")))
        self.assertTrue(text.endswith((CODEX / "tools.md").read_text()))


if __name__ == "__main__":
    unittest.main()
