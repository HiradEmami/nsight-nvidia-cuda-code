#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every command in agent/hooks/ that is the agent's to run is on its PATH (the agent Dockerfile
links it into /usr/local/bin), and the agent's text (prompts, CLAUDE.md, skills, knowledge, intent
packs, and the hooks' own messages) names each command bare.
"""
import os
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DOCKERFILE = REPO / "harness" / "images" / "agent" / "Dockerfile"
HOOKS = REPO / "agent" / "hooks"


def linked():
    """The names the Dockerfile links into /usr/local/bin from libexec/nsight."""
    text = DOCKERFILE.read_text()
    names = set(re.findall(r"ln -s /usr/local/libexec/nsight/(?:hooks/)?([\w-]+) /usr/local/bin/\1\b", text))
    for words in re.findall(r"for cmd in ([\w -]+); do\s*\\?\s*ln -s /usr/local/libexec/nsight/hooks/\$cmd "
                            r"/usr/local/bin/\$cmd", text):
        names.update(words.split())
    return names


def agent_text():
    """(path, text) of everything the agent reads or is told by a hook."""
    roots = [REPO / "agent" / d for d in ("subagents", "skills", "knowledge", "intents", "codex")]
    roots += sorted(REPO.glob("integrations/*/agent"))
    files = [REPO / "agent" / "CLAUDE.md"] + [p for r in roots for p in sorted(r.rglob("*")) if p.is_file()]
    files += [p for p in sorted(HOOKS.iterdir()) if p.is_file()]
    for p in files:
        try:
            yield p, p.read_text()
        except UnicodeDecodeError:
            continue


def registrations():
    """The lines that register hooks: settings.json's, Codex's config's and the roles' frontmatter's
    `command` lines."""
    files = [REPO / "agent" / "settings.json", REPO / "agent" / "codex" / "config.toml"]
    files += sorted((REPO / "agent" / "subagents").glob("*.md"))
    return "\n".join(line for p in files for line in p.read_text().splitlines()
                     if re.match(r'\s*"?command"?\s*[:=]', line))


class AgentCommands(unittest.TestCase):
    def test_every_hook_command_the_agent_runs_is_on_path(self):
        """The executables in agent/hooks/ that no hook registration names are the agent's to run."""
        registered = registrations()
        tools = {p.name for p in HOOKS.iterdir() if p.is_file() and not p.name.startswith("_")
                 and not re.search(r"hooks/%s\b" % re.escape(p.name), registered)}
        self.assertIn("nsight-frontier", tools)
        self.assertLessEqual(tools, linked())

    def test_commands_are_named_bare_not_by_their_install_path(self):
        for path, text in agent_text():
            if path.parent == HOOKS:
                continue  # hooks find their siblings by path
            for n, line in enumerate(text.splitlines(), 1):
                if re.match(r"\s*command\s*[:=]", line):
                    continue  # a hook registration in frontmatter or config
                self.assertNotRegex(line, r"/usr/local/libexec/nsight/(?:hooks/)?[\w-]+(?![\w./-])",
                                    msg="%s:%d" % (path.relative_to(REPO), n))

    def test_every_command_is_executable(self):
        # A script with a shebang in agent/hooks/ or libexec/, not a .py module, is a command.
        for d in (HOOKS, REPO / "libexec"):
            for p in sorted(d.iterdir()):
                if p.is_file() and p.suffix != ".py" and p.read_bytes()[:2] == b"#!":
                    with self.subTest(command=str(p.relative_to(REPO))):
                        self.assertTrue(os.access(p, os.X_OK))


if __name__ == "__main__":
    unittest.main()
