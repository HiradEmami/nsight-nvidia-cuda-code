# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""What the agent's prompts and the hooks' messages name exists where the agent runs: the
tools the roles need, the installed knowledge paths, the commands it is told to run, a Codex
mapping for every Claude tool, and the words each Stop hook accepts."""
import json
import re
import sys
import unittest
from pathlib import Path

from tests.helpers import load_script

SUBAGENTS = Path(__file__).resolve().parent.parent / "agent" / "subagents"


def _frontmatter_tools(text):
    m = re.search(r"^tools:\s*(.+)$", text, re.M)
    return [t.strip() for t in m.group(1).split(",")] if m else []


class TestWorkerTools(unittest.TestCase):
    def test_workers_can_stop_their_own_commands(self):
        for role in ("apply", "verify"):
            with self.subTest(role=role):
                self.assertIn("TaskStop", _frontmatter_tools((SUBAGENTS / f"{role}.md").read_text()))


class TestInstalledKnowledgePaths(unittest.TestCase):
    """Every installed knowledge or intent path a prompt, skill, knowledge or intent file names
    exists in the repository: agent/knowledge/ and each integration's agent/knowledge/ install to
    /usr/local/share/nsight/knowledge/, agent/intents/ to /usr/local/share/nsight/intents/."""

    def test_named_paths_exist(self):
        agent = SUBAGENTS.parent
        repo = agent.parent
        knowledge = [agent / "knowledge"] + sorted(repo.glob("integrations/*/agent/knowledge"))
        roots = {"knowledge": knowledge, "intents": [agent / "intents"]}
        named = re.compile(r"/usr/local/share/nsight/(knowledge|intents)/([\w./-]+\.md)")
        sources = [p for pattern in ("subagents/*.md", "knowledge/**/*.md", "intents/**/*.md",
                                     "skills/**/*.md", "CLAUDE.md") for p in agent.glob(pattern)]
        sources += [p for k in knowledge[1:] for p in k.glob("**/*.md")]
        missing = []
        for path in sources:
            for tree, rel in named.findall(path.read_text()):
                if not any((root / rel).is_file() for root in roots[tree]):
                    missing.append(f"{path.relative_to(repo)} names {tree}/{rel}")
        self.assertEqual(missing, [])

    def test_sanitizer_rule_reaches_propose_verify_and_adversary_in_every_gpu_domain(self):
        # The role bodies are domain-free: in every domain whose claims carry an nsys capture,
        # the topics each of these roles gets name the sanitizer reference.
        agent = SUBAGENTS.parent
        knowledge = [agent / "knowledge"] + sorted(agent.parent.glob("integrations/*/agent/knowledge"))
        domains = [m.parent for k in knowledge for m in sorted(k.glob("*/manifest.json"))
                   if "claim_evidence" in json.loads(m.read_text())]
        self.assertGreater(len(domains), 1)
        for domain in domains:
            roles = json.loads((domain / "manifest.json").read_text())["roles"]
            for role in ("propose", "verify", "adversary"):
                texts = [(agent / "knowledge" / t if "/" in t else domain / t).with_suffix(".md")
                         .read_text() for t in roles[role]]
                with self.subTest(domain=domain.name, role=role):
                    self.assertTrue(any("cuda/reference/sanitizer.md" in t for t in texts))



class TestPromptsNameTheHooksVocabulary(unittest.TestCase):
    """The words a Stop hook accepts are the words the role's prompt teaches."""

    HOOKS = SUBAGENTS.parent / "hooks"

    def test_verify_names_every_verdict_level_and_claim_kind(self):
        sys.path.insert(0, str(self.HOOKS))
        hook = load_script(self.HOOKS / "stop-verify", "stop_verify")
        text = (SUBAGENTS / "verify.md").read_text()
        for word in hook._VERDICTS + hook._LEVELS + hook.CLAIM_KINDS:
            with self.subTest(word=word):
                self.assertIn(word, text)

    def test_adversary_verdicts_are_named_in_its_description_and_the_orchestrators_roles(self):
        sys.path.insert(0, str(self.HOOKS))
        verdicts = load_script(self.HOOKS / "stop-adversary", "stop_adversary").ADVERSARY_VERDICTS
        adversary = (SUBAGENTS / "adversary.md").read_text()
        description = re.search(r"^description:(.*)$", adversary, re.M).group(1)
        roles = (SUBAGENTS / "orchestrator.md").read_text()
        roles = roles[roles.index("- **`adversary`**"):][:300]
        for verdict in verdicts:
            with self.subTest(verdict=verdict):
                self.assertIn(verdict, description)
                self.assertIn(verdict, roles)


AGENT = SUBAGENTS.parent
REPO = AGENT.parent
# What the agent reads: the prompts, skills, knowledge and intents (a README is an author's).
PROSE = [p for p in [AGENT / "CLAUDE.md"] + sorted(SUBAGENTS.glob("*.md"))
         + sorted(AGENT.glob("skills/**/*.md")) + sorted(AGENT.glob("knowledge/**/*.md"))
         + sorted(AGENT.glob("intents/**/*.md")) + sorted(REPO.glob("integrations/*/agent/**/*.md"))
         if p.name != "README.md"]


def on_path():
    """The commands on the agent image's PATH: what its Dockerfile links into /usr/local/bin and
    each integration's agent/bin/."""
    text = (REPO / "harness/images/agent/Dockerfile").read_text()
    names = set(re.findall(r"ln -s \S+ /usr/local/bin/([\w-]+)", text))
    for loop in re.findall(r"for cmd in ([^;]+); do\s*\\?\s*ln -s \S+ /usr/local/bin/\$cmd", text):
        names.update(loop.split())
    return names | {p.name for p in REPO.glob("integrations/*/agent/bin/*")}


def programs():
    """The programs the agent image carries: the hooks' and the engine's executables."""
    hooks = {p.name for p in (AGENT / "hooks").iterdir() if p.is_file() and "." not in p.name}
    engine = {p.name for p in (REPO / "libexec").iterdir()
              if p.is_file() and "." not in p.name and p.name.startswith("nsight-")}
    return hooks | (engine & set(re.findall(r"libexec/(nsight-[\w-]+)",
                                             (REPO / "harness/images/agent/Dockerfile").read_text())))


class TestCommandsAreOnPath(unittest.TestCase):
    """A command a prompt or a hook's message tells the agent to run, by its bare name, is on
    the image's PATH."""

    def test_every_command_the_agent_is_told_to_run_is_on_path(self):
        names = "|".join(sorted(map(re.escape, programs()), key=len, reverse=True))
        told = re.compile(r"(?:`|\b[Rr]un )(%s)(?![\w-])" % names)
        hooks = [p for p in (AGENT / "hooks").iterdir() if p.is_file() and "__pycache__" not in p.parts]
        path, missing = on_path(), []
        for f in PROSE + hooks:
            for name in set(told.findall(f.read_text())) - path:
                missing.append(f"{f.relative_to(REPO)}: {name}")
        self.assertEqual(sorted(missing), [])


class TestCodexToolMapping(unittest.TestCase):
    """Every Claude Code tool a role's frontmatter or the prompts name has its Codex mapping in
    agent/codex/tools.md. Bash is Codex's own shell."""

    CLAUDE_TOOLS = ("Agent", "AskUserQuestion", "SendMessage", "TaskStop", "TaskOutput", "Read",
                    "Edit", "Write", "Glob", "Grep", "Skill", "WebFetch", "WebSearch", "TodoWrite",
                    "NotebookEdit", "Monitor")

    def test_every_named_tool_has_a_codex_line(self):
        named = set()
        for f in [AGENT / "CLAUDE.md"] + sorted(SUBAGENTS.glob("*.md")):
            text = f.read_text()
            named.update(_frontmatter_tools(text))
            named.update(re.findall(r"`(%s)`" % "|".join(self.CLAUDE_TOOLS), text))
            named.update(re.findall(r"\bthe (%s) tool\b" % "|".join(self.CLAUDE_TOOLS), text))
        mapping = (AGENT / "codex" / "tools.md").read_text()
        self.assertEqual(sorted(t for t in named - {"Bash"} if not re.search(r"\b%s" % t, mapping)), [])


if __name__ == "__main__":
    unittest.main()
