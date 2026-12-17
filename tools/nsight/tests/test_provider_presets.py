#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Provider presets: the shipped ones carry the design's values, operator files override or
add, and every name taken from a file or a selection is validated before it is opened.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "libexec"))
from nsight_provider import ProviderError, load_presets, load_selection  # noqa: E402


class Presets(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)

    def operator_preset(self, agent, filename, text):
        d = self.home / "presets" / agent
        d.mkdir(parents=True, exist_ok=True)
        (d / filename).write_text(text)
        return d / filename

    def test_shipped_presets_carry_the_specs_values(self):
        claude = load_presets("claude", self.home, REPO / "libexec", roots=[])
        self.assertEqual(set(claude), {"anthropic", "openrouter"})
        self.assertEqual(claude["openrouter"].key_header, "bearer")
        self.assertEqual(claude["anthropic"].credentials, ("api-key", "setup-token"))
        codex = load_presets("codex", self.home, REPO / "libexec", roots=[])
        self.assertEqual(set(codex), {"openai", "openrouter", "chatgpt"})
        chatgpt = codex["chatgpt"]
        self.assertEqual((chatgpt.upstream, chatgpt.path, chatgpt.credentials),
                         ("https://chatgpt.com", "/backend-api/codex", ("login",)))
        self.assertEqual(chatgpt.model, "")
        self.assertEqual(codex["openai"].upstream, "https://api.openai.com")

    def contributed(self, agent, filename, text):
        root = self.home / "integrations"
        d = root / "provider"
        (d / "presets" / agent).mkdir(parents=True, exist_ok=True)
        (d / "presets" / agent / filename).write_text(text)
        (d / "integration.toml").write_text(
            'name = "provider"\ndescription = "a provider"\n[contributes]\n'
            '"provider.presets.%s" = "presets/%s"\n' % (agent, agent))
        return root

    def test_an_integration_can_contribute_presets_that_an_operator_file_still_overrides(self):
        root = self.contributed("claude", "extra.toml",
                                'name = "extra"\nupstream = "https://extra.example"\ncredentials = ["api-key"]\n')
        got = load_presets("claude", self.home, REPO / "libexec", roots=[root])
        self.assertEqual(got["extra"].upstream, "https://extra.example")
        self.assertIn("anthropic", got)
        self.assertNotIn("extra", load_presets("codex", self.home, REPO / "libexec", roots=[root]))
        self.operator_preset("claude", "extra.toml",
                             'name = "extra"\nupstream = "https://mine.example"\ncredentials = ["api-key"]\n')
        self.assertEqual(load_presets("claude", self.home, REPO / "libexec", roots=[root])["extra"].upstream,
                         "https://mine.example")

    def test_operator_preset_overrides_a_shipped_one_and_can_add_one(self):
        self.operator_preset("claude", "hub.toml",
                             'name = "hub"\nupstream = "https://hub.example"\ncredentials = ["api-key"]\n')
        self.operator_preset("claude", "mine.toml",
                             'name = "mine"\nupstream = "https://mine.example"\ncredentials = ["api-key"]\n')
        presets = load_presets("claude", self.home, REPO / "libexec", roots=[])
        self.assertEqual(presets["hub"].upstream, "https://hub.example")
        self.assertEqual(presets["mine"].upstream, "https://mine.example")
        self.assertEqual(presets["anthropic"].upstream, "https://api.anthropic.com")

    def test_a_malformed_operator_preset_names_its_file(self):
        f = self.operator_preset("claude", "broken.toml", "name = = \n")
        with self.assertRaises(ProviderError) as cm:
            load_presets("claude", self.home, REPO / "libexec", roots=[])
        self.assertIn(str(f), str(cm.exception))

    def test_upstream_must_be_https_and_name_must_match_the_filename(self):
        f = self.operator_preset("claude", "plain.toml",
                                 'name = "plain"\nupstream = "http://x.example"\ncredentials = ["api-key"]\n')
        with self.assertRaises(ProviderError) as cm:
            load_presets("claude", self.home, REPO / "libexec", roots=[])
        self.assertIn(str(f), str(cm.exception))
        f.unlink()
        g = self.operator_preset("claude", "one.toml",
                                 'name = "two"\nupstream = "https://x.example"\ncredentials = ["api-key"]\n')
        with self.assertRaises(ProviderError) as cm:
            load_presets("claude", self.home, REPO / "libexec", roots=[])
        self.assertIn(str(g), str(cm.exception))

    def test_upstream_may_carry_a_path_prefix_but_never_credentials_or_a_query(self):
        self.operator_preset("claude", "ok.toml",
                             'name = "ok"\nupstream = "https://x.example/api/"\ncredentials = ["api-key"]\n')
        self.assertEqual(load_presets("claude", self.home, REPO / "libexec", roots=[])["ok"].upstream,
                         "https://x.example/api")
        (self.home / "presets/claude/ok.toml").unlink()
        for bad in ("https://user:pw@x.example", "https://x.example?q=1", "https://x.example/a b",
                    "https://x.example/#f"):
            f = self.operator_preset("claude", "bad.toml",
                                     'name = "bad"\nupstream = "%s"\ncredentials = ["api-key"]\n' % bad)
            with self.assertRaises(ProviderError, msg=bad):
                load_presets("claude", self.home, REPO / "libexec", roots=[])
            f.unlink()

    def test_a_port_the_egress_proxy_does_not_connect_to_is_refused_with_the_reason(self):
        # tinyproxy's ConnectPort is 443: another port would fail at the first request.
        self.operator_preset("claude", "up.toml",
                             'name = "up"\nupstream = "https://hub.example:8443"\ncredentials = ["api-key"]\n')
        with self.assertRaisesRegex(ProviderError, "443"):
            load_presets("claude", self.home, REPO / "libexec", roots=[])

    def test_a_field_the_agent_does_not_use_is_refused_not_ignored(self):
        for agent, field in (("claude", 'path = "/v1"'), ("claude", 'model = "m"'),
                             ("codex", '[models]\nopus = "m"')):
            head = 'name = "x1"\nupstream = "https://hub.example"\ncredentials = ["api-key"]\n'
            self.operator_preset(agent, "x1.toml", (head + field) if field.startswith("[") else (field + "\n" + head))
            with self.assertRaisesRegex(ProviderError, "not used by", msg=agent + field):
                load_presets(agent, self.home, REPO / "libexec", roots=[])

    def test_an_unknown_field_is_refused_not_ignored(self):
        # context_window is one: Codex's own model catalog decides the window.
        self.operator_preset("codex", "x1.toml", 'name = "x1"\nupstream = "https://hub.example"\n'
                             'context_window = 1000\ncredentials = ["api-key"]\n')
        with self.assertRaisesRegex(ProviderError, "context_window"):
            load_presets("codex", self.home, REPO / "libexec", roots=[])

    def test_env_and_model_names_cannot_inject_into_the_env_file(self):
        # provider.env is sourced by bash: a name that is not a plain identifier never gets there.
        for extra in ('[env]\n"X=$(touch PWNED);Y" = "v"\n', '[env]\nmy-var = "x"\n', '[env]\nFOO = 5\n',
                      '[models]\n"a=1;touch PWNED;b" = "m"\n', '[models]\nflagship = "m"\n'):
            self.operator_preset("claude", "x1.toml", 'name = "x1"\nupstream = "https://hub.example"\n'
                                 'credentials = ["api-key"]\n' + extra)
            with self.assertRaises(ProviderError, msg=extra):
                load_presets("claude", self.home, REPO / "libexec", roots=[])

    def test_a_model_name_is_a_plain_identifier(self):
        for bad in ('a"b', "a b", "m-\U0001F600", "a\\nb", "../x", ""):
            self.operator_preset("codex", "x1.toml", 'name = "x1"\nupstream = "https://hub.example"\n'
                                 'model = %s\ncredentials = ["api-key"]\n' % json.dumps(bad, ensure_ascii=False))
            with self.assertRaisesRegex(ProviderError, "model", msg=repr(bad)):
                load_presets("codex", self.home, REPO / "libexec", roots=[])

    def test_what_the_host_accepts_the_proxy_accepts(self):
        # The proxy (harness/images/proxy/credproxy.py) refuses a route it dislikes and the pod
        # then fails to start: every upstream/path the loader lets through must survive its check.
        self.operator_preset("claude", "up.toml",
                             'name = "up"\nupstream = "https://Hub.Example.COM:443/API"\ncredentials = ["api-key"]\n')
        self.assertEqual(load_presets("claude", self.home, REPO / "libexec", roots=[])["up"].upstream,
                         "https://hub.example.com:443/API")
        for bad in ("https://hub.example:99999", "https://hub.example:0x50", "https://[::1]",
                    "https://-bad.example", "https://hub..example/"):
            self.operator_preset("claude", "up.toml",
                                 'name = "up"\nupstream = "%s"\ncredentials = ["api-key"]\n' % bad)
            with self.assertRaises(ProviderError, msg=bad):
                load_presets("claude", self.home, REPO / "libexec", roots=[])
        self.operator_preset("codex", "slash.toml",
                             'name = "slash"\nupstream = "https://x.example"\npath = "/v1/"\n'
                             'credentials = ["api-key"]\n')
        with self.assertRaises(ProviderError):
            load_presets("codex", self.home, REPO / "libexec", roots=[])

    def test_unknown_credential_kind_is_refused(self):
        self.operator_preset("claude", "k.toml",
                             'name = "k"\nupstream = "https://x.example"\ncredentials = ["password"]\n')
        with self.assertRaises(ProviderError):
            load_presets("claude", self.home, REPO / "libexec", roots=[])

    def test_names_that_are_paths_are_refused(self):
        sel = self.home / "provider"
        sel.mkdir()
        for bad in ("../x", "a/b", "", "Up", "x"):
            (sel / "claude.toml").write_text('preset = "%s"\ncredential = "api-key"\n' % bad)
            with self.assertRaises(ProviderError, msg=repr(bad)):
                load_selection("claude", self.home)
        with self.assertRaises(ProviderError):
            load_selection("../claude", self.home)
        with self.assertRaises(ProviderError):
            load_presets("../etc", self.home, REPO / "libexec", roots=[])

    def test_selection_is_none_when_absent(self):
        self.assertIsNone(load_selection("claude", self.home))

    def test_subdirectories_of_the_presets_dir_are_ignored(self):
        d = self.home / "presets" / "claude"
        (d / "sub").mkdir(parents=True)
        (d / "sub" / "x.toml").write_text("name = = ")
        load_presets("claude", self.home, REPO / "libexec", roots=[])  # must not raise


if __name__ == "__main__":
    unittest.main()


