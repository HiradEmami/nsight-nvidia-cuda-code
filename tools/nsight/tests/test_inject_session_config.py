#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for agent/hooks/inject-session-config: the session's config, where its environment
is published, and the integrations the operator set up, injected at session and role start.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parent.parent / "agent" / "hooks" / "inject-session-config"


class InjectSessionConfig(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / ".nsight").mkdir()

    def inject(self, payload, env=None):
        r = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload),
                           capture_output=True, text=True, cwd=self.root,
                           env=dict(os.environ, **(env or {})))
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]

    def test_a_role_gets_config_environment_and_integrations(self):
        (self.root / ".nsight" / "session.yaml").write_text("schema: 1\ncommands:\n  gate: make test\n")
        (self.root / ".nsight" / "session.yaml").write_text(
            "schema: 1\ncommands:\n  gate: make test\nsubstrate:\n  kind: demo\n  gpu: gb10\n")
        (self.root / ".nsight" / "environment.json").write_text(json.dumps(
            {"reference": "nvcr.io/nvidia/cuda:13", "tools": "nsys-2026.5.1-ncu-2026.3.0-ccache-4.10.2"}))
        (self.root / ".nsight" / "host.json").write_text(json.dumps(
            {"name": "s", "mounts": [], "integrations": {"demo": True}, "notify": False}))
        roots = self.demo_root()
        text = self.inject({"hook_event_name": "SubagentStart", "agent_type": "verify"},
                           env={"NSIGHT_INTEGRATIONS": str(roots)})
        self.assertIn("BEGIN session config", text)
        self.assertIn("gate: make test", text)
        self.assertIn("job environment image nvcr.io/nvidia/cuda:13", text)
        self.assertIn("jobs on demo: every nsight-run job runs in the job environment, nvcr.io/nvidia/cuda:13, with Nsight AI Agent's tools bundle "
                      "beside it at /opt/nsight-tools (Nsight Systems 2026.5.1, Nsight Compute "
                      "2026.3.0, ccache 4.10.2)", text)
        self.assertIn("time limit the substrate's (`nsight-run describe` shows it) per job", text)
        self.assertIn("notify (operator email, set up by the operator on this host): false", text)
        self.assertIn("  demo: true", text)
        self.assertNotIn("mounts", text)

    def test_every_role_is_pointed_at_the_operators_notes(self):
        notes = self.root / ".nsight" / "notes"
        notes.mkdir()
        (notes / "how-the-gate-works.md").write_text("x")
        (notes / "b.md").write_text("y")
        (notes / "linked.md").symlink_to(notes / "b.md")
        text = self.inject({"hook_event_name": "SubagentStart", "agent_type": "apply"})
        self.assertIn("the operator's notes (read each before you act; they hold for every role): "
                      ".nsight/notes/b.md, .nsight/notes/how-the-gate-works.md", text)

    def test_no_notes_no_line(self):
        text = self.inject({"hook_event_name": "SubagentStart", "agent_type": "apply"})
        self.assertNotIn("operator's notes", text)

    def demo_root(self):
        """An integrations root holding one substrate, `demo`."""
        roots = self.root.parent / (self.root.name + "-integrations")
        demo = roots / "demo"
        demo.mkdir(parents=True)
        (demo / "integration.toml").write_text(
            'name = "demo"\ndescription = "x"\n[broker]\n'
            'state = "demo/sessions"\n[substrate]\nkind = "demo"\nhint = "a demo place for jobs"\n')
        self.addCleanup(lambda: __import__("shutil").rmtree(roots, ignore_errors=True))
        return roots

    def test_the_installed_substrates_are_listed_with_what_each_is(self):
        roots = self.demo_root()
        (self.root / ".nsight" / "host.json").write_text(json.dumps({"name": "s"}))
        text = self.inject({"hook_event_name": "SessionStart"},
                           env={"NSIGHT_INTEGRATIONS": str(roots)})
        self.assertIn("substrates (nsight-run pin --kind <kind> <gpu>):", text)
        self.assertIn("  demo: a demo place for jobs", text)

    def test_only_the_substrates_the_host_set_up_are_offered(self):
        roots = self.demo_root()
        other = roots / "other"
        other.mkdir()
        (other / "integration.toml").write_text(
            'name = "other"\ndescription = "x"\n[broker]\n'
            'state = "other/sessions"\n[substrate]\nkind = "other"\nhint = "a second place"\n')
        (self.root / ".nsight" / "host.json").write_text(json.dumps(
            {"name": "s", "integrations": {"demo": True, "other": False}}))
        text = self.inject({"hook_event_name": "SessionStart"}, env={"NSIGHT_INTEGRATIONS": str(roots)})
        self.assertIn("  demo: a demo place for jobs", text)
        self.assertNotIn("  other: a second place", text)

    def test_with_no_substrate_set_up_the_list_says_so(self):
        roots = self.demo_root()
        sys.path.insert(0, str(HOOK.parent.parent.parent / "libexec"))
        import nsight_integrations
        every = nsight_integrations.discover(nsight_integrations.default_roots(
            HOOK.parent.parent.parent / "libexec") + [roots])
        (self.root / ".nsight" / "host.json").write_text(json.dumps(
            {"name": "s", "integrations": {i.name: False for i in every.integrations}}))
        text = self.inject({"hook_event_name": "SessionStart"}, env={"NSIGHT_INTEGRATIONS": str(roots)})
        self.assertNotIn("demo: a demo place for jobs", text)
        self.assertIn("none is set up on this host", text)

    def test_session_start_gets_the_same_block(self):
        (self.root / ".nsight" / "host.json").write_text(json.dumps({"name": "s"}))
        text = self.inject({"hook_event_name": "SessionStart"})
        self.assertIn("integrations: not recorded", text)
        self.assertIn(".nsight/session.yaml: not written yet", text)


    # The operator's limits are not shown to the roles: a budget in view all the time skews how
    # they spread their work. Only propose hears of the cycle limit, in the last stretch
    # (inject-intent-contract). The limits live in the host record, never in session.yaml.
    def write_host(self, record):
        (self.root / ".nsight" / "host.json").write_text(json.dumps(record))

    LIMITED = {"name": "s1x", "integrations": {"alpha": True},
               "limits": {"max_cycles": 30, "cost_usd": {"alpha": 12.5, "beta": 7}}}

    def test_the_limits_are_left_out_of_the_host_record(self):
        self.write_host(self.LIMITED)
        for payload in ({"hook_event_name": "SessionStart"},
                        {"hook_event_name": "SubagentStart", "agent_type": "propose"},
                        {"hook_event_name": "SubagentStart", "agent_type": "apply"}):
            with self.subTest(payload=payload):
                text = self.inject(payload)
                self.assertIn("  alpha: true", text)
                for word in ("limits", "max_cycles", "cost_usd", "12.5", "30"):
                    self.assertNotIn(word, text)

    def test_a_host_record_that_is_not_utf8_or_is_a_symlink_is_left_out(self):
        """The block reads host.json as every hook reads a .nsight file: undecodable bytes do not
        stop the hook, and a link to another file is not followed."""
        host = self.root / ".nsight" / "host.json"
        host.write_bytes(b'{"name": "s", "integrations": {"alpha": true}, "x": "\xff"}')
        text = self.inject({"hook_event_name": "SessionStart"})
        self.assertIn("BEGIN session config", text)
        other = self.root.parent / (self.root.name + "-elsewhere.json")
        other.write_text(json.dumps({"name": "s", "integrations": {"alpha": True}}))
        self.addCleanup(other.unlink)
        host.unlink()
        host.symlink_to(other)
        text = self.inject({"hook_event_name": "SessionStart"})
        self.assertNotIn("alpha", text)

    def test_session_yaml_is_injected_unchanged(self):
        body = "schema: 1\ncommands:\n  gate: make test\nsubstrate:\n  kind: demo"
        (self.root / ".nsight" / "session.yaml").write_text(body + "\n")
        self.assertIn(body, self.inject({"hook_event_name": "SessionStart"}))

    def test_the_post_compact_block_leaves_them_out_too(self):
        self.write_host(self.LIMITED)
        sys.path.insert(0, str(HOOK.parent))
        self.addCleanup(sys.path.remove, str(HOOK.parent))
        import _nsight_session_block
        block = _nsight_session_block.config_block(self.root, ["host.json"])
        self.assertIn("alpha: true", block)
        for word in ("limits", "max_cycles", "cost_usd"):
            self.assertNotIn(word, block)


if __name__ == "__main__":
    unittest.main()
