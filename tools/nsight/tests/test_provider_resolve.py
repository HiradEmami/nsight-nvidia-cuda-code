#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Resolving a selection into an agent's environment, and the env file that carries it.
"""
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "libexec"))
from nsight_provider import (LOGIN_TOKEN_HOSTS, ProviderError, agent_environment, codex_config,  # noqa: E402
                           derived_allowlist, render_env_file, resolve, routes)
from tests.helpers import write_test_presets  # noqa: E402
from tests.test_credproxy import credproxy  # noqa: E402

LIBEXEC = REPO / "libexec"
LOOP = "http://127.0.0.1"
KEY_PH, OAT_PH = "PLACEHOLDER-KEY-0123456789", "PLACEHOLDER-OAT"


class Resolve(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        write_test_presets(self.home)

    def configure(self, agent, preset, kind, secret="sk-abc12345", extra="", mode=0o600):
        (self.home / "provider").mkdir(exist_ok=True)
        (self.home / "provider" / (agent + ".toml")).write_text(
            'preset = "%s"\ncredential = "%s"\n%s' % (preset, kind, extra))
        d = self.home / "credentials" / agent
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        f = d / "secret"
        f.write_text(secret + "\n")
        os.chmod(f, mode)
        return f

    def configure_login(self, agent="codex", preset="chatgpt", content=None, mode=0o600):
        (self.home / "provider").mkdir(exist_ok=True)
        (self.home / "provider" / (agent + ".toml")).write_text(
            'preset = "%s"\ncredential = "login"\n' % preset)
        d = self.home / "credentials" / agent
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        f = d / "auth.json"
        if content is None:
            content = json.dumps({"auth_mode": "chatgpt", "tokens": {
                "id_token": "i.d.t", "access_token": "a.c.c", "refresh_token": "rt-login-0123456789",
                "account_id": "acct-1"}})
        f.write_text(content)
        os.chmod(f, mode)
        return f

    def resolved(self, agent, preset, kind, secret, extra=""):
        self.configure(agent, preset, kind, secret, extra)
        return resolve(agent, self.home, LIBEXEC)

    def test_claude_gateway_environment_points_at_the_proxy_with_a_placeholder(self):
        env = agent_environment(self.resolved("claude", "gateway", "api-key", "sk-abc12345"))
        self.assertEqual(env["ANTHROPIC_BASE_URL"], LOOP + ":8201")
        self.assertEqual(env["ANTHROPIC_API_KEY"], KEY_PH)
        self.assertEqual(env["ANTHROPIC_DEFAULT_OPUS_MODEL"], "vendor/claude-opus")
        self.assertEqual(env["CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS"], "1")
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", env)

    def test_claude_anthropic_setup_token_uses_the_oauth_variable(self):
        env = agent_environment(self.resolved("claude", "anthropic", "setup-token", "sk-ant-oat01-xyz"))
        self.assertEqual(env, {"ANTHROPIC_BASE_URL": LOOP + ":8201", "CLAUDE_CODE_OAUTH_TOKEN": OAT_PH,
                               "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"})

    def test_claude_anthropic_api_key(self):
        env = agent_environment(self.resolved("claude", "anthropic", "api-key", "sk-ant-api03-xyz"))
        self.assertEqual(env, {"ANTHROPIC_BASE_URL": LOOP + ":8201", "ANTHROPIC_API_KEY": KEY_PH,
                               "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"})

    def test_claude_openrouter_uses_the_bearer_variable(self):
        env = agent_environment(self.resolved("claude", "openrouter", "api-key", "sk-or-12345678"))
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], KEY_PH)
        self.assertEqual(env["ANTHROPIC_BASE_URL"], LOOP + ":8201")
        self.assertNotIn("ANTHROPIC_API_KEY", env)

    def test_codex_environment_is_the_placeholder_alone_and_its_config_is_a_toml_file(self):
        r = self.resolved("codex", "gateway", "api-key", "k-123456789")
        self.assertEqual(agent_environment(r), {"NSIGHT_CODEX_KEY": KEY_PH})
        text = codex_config(r)
        self.assertTrue(text.startswith("# nsight: model provider\n"))
        c = tomllib.loads(text)
        self.assertEqual((c["model_provider"], c["model"]), ("nsight", "vendor/model-1"))
        self.assertNotIn("model_context_window", c)
        self.assertEqual(c["model_providers"]["nsight"],
                         {"name": "gateway", "base_url": LOOP + ":8202/v1", "env_key": "NSIGHT_CODEX_KEY",
                          "wire_api": "responses"})

    def test_codex_openai_config_pins_no_model(self):
        c = tomllib.loads(codex_config(self.resolved("codex", "openai", "api-key", "sk-openai-123")))
        self.assertEqual(c["model_providers"]["nsight"]["base_url"], LOOP + ":8202/v1")
        self.assertNotIn("model", c)

    def test_no_secret_reaches_the_environment_or_the_routes(self):
        secret = "sk-SECRET-VALUE-0123456789"
        for agent, preset, kind in (("claude", "gateway", "api-key"), ("claude", "anthropic", "setup-token"),
                                    ("claude", "openrouter", "api-key"), ("codex", "gateway", "api-key"),
                                    ("codex", "openai", "api-key")):
            r = self.resolved(agent, preset, kind, secret)
            blob = json.dumps([agent_environment(r), routes(r), derived_allowlist(r)])
            self.assertNotIn(secret, blob, msg=(agent, preset, kind))
            self.assertFalse(hasattr(r, "credential"), "Resolved must not carry the secret")

    def test_claude_routes(self):
        r = self.resolved("claude", "gateway", "api-key", "sk-abc12345")
        route = routes(r)["routes"][0]
        self.assertEqual(route, {"name": "claude", "listen": 8201, "upstream_host": "gateway.example.com",
                                 "upstream_prefix": "", "path_allow": ["/v1/messages", "/v1/messages/count_tokens",
                                                                       "/v1/models", "/v1/models/"],
                                 "auth": {"header": "x-api-key"},
                                 "secret_file": "/credentials/claude/secret",
                                 "usage": {"format": "anthropic", "path": "/v1/messages",
                                           "require_counters": False}})
        r = self.resolved("claude", "openrouter", "api-key", "sk-or-12345678")
        route = routes(r)["routes"][0]
        self.assertEqual((route["upstream_host"], route["upstream_prefix"], route["auth"]),
                         ("openrouter.ai", "/api", {"header": "authorization", "scheme": "Bearer"}))
        r = self.resolved("claude", "anthropic", "setup-token", "sk-ant-oat01-xyz")
        self.assertEqual(routes(r)["routes"][0]["auth"], {"header": "authorization", "scheme": "Bearer"})
        self.assertEqual(routes(r)["routes"][0]["upstream_host"], "api.anthropic.com")

    def test_codex_routes(self):
        r = self.resolved("codex", "gateway", "api-key", "k-123456789")
        route = routes(r)["routes"][0]
        self.assertEqual(route, {"name": "codex", "listen": 8202, "upstream_host": "gateway.example.com",
                                 "upstream_prefix": "", "path_allow": ["/v1/responses", "/v1/models"],
                                 "auth": {"header": "authorization", "scheme": "Bearer"},
                                 "secret_file": "/credentials/codex/secret",
                                 "usage": {"format": "openai", "path": "/v1/responses",
                                           "require_counters": False}})

    def test_every_path_a_route_forwards_that_generates_is_counted(self):
        """Through credproxy's own path check: what the CLIs call passes, and of the provider's
        other paths, which spend (batches, completions, files), none does."""
        for agent, preset, kind, ok, spend in (
                ("claude", "gateway", "api-key",
                 ["/v1/messages?beta=true", "/v1/messages/count_tokens?beta=true", "/v1/models",
                  "/v1/models/claude-x"],
                 ["/v1/messages/batches", "/v1/complete", "/v1/./messages", "/v1/files", "/v1/messages/"]),
                ("codex", "gateway", "api-key", ["/v1/responses", "/v1/models?client_version=1"],
                 ["/v1/chat/completions", "/v1/responses/compact", "/v1/./responses", "/v1/batches",
                  "/v1/realtime/calls"])):
            route = routes(self.resolved(agent, preset, kind, "k-123456789"))["routes"][0]
            credproxy.check_route(route)
            for path in ok:
                self.assertTrue(credproxy.path_allowed(path, route["path_allow"]), msg=(agent, path))
            for path in spend:
                self.assertFalse(credproxy.path_allowed(path, route["path_allow"]), msg=(agent, path))
            counted = [a for a in route["path_allow"] if a == route["usage"]["path"]]
            self.assertEqual(counted, [route["usage"]["path"]], msg=agent)

    def test_codex_chatgpt_login_environment_routes_and_allowlist(self):
        f = self.configure_login()
        r = resolve("codex", self.home, LIBEXEC)
        self.assertEqual((r.credential_kind, r.secret_file), ("login", f))
        env = agent_environment(r)
        self.assertEqual(env, {"NSIGHT_CODEX_KEY": "PLACEHOLDER-LOGIN"})
        self.assertEqual(tomllib.loads(codex_config(r))["model_providers"]["nsight"]["base_url"],
                         LOOP + ":8202/backend-api/codex")
        self.assertEqual(routes(r)["routes"], [{
            "name": "codex", "listen": 8202, "upstream_host": "chatgpt.com", "upstream_prefix": "",
            "path_allow": ["/backend-api/codex/responses", "/backend-api/codex/models"], "auth": {"kind": "oauth"},
            "credentials_file": "/credentials/codex/auth.json",
            "usage": {"format": "openai", "path": "/backend-api/codex/responses", "require_counters": False}}])
        self.assertEqual(derived_allowlist(r), [r"^chatgpt\.com$", r"^auth\.openai\.com$"])
        blob = json.dumps([env, routes(r)])
        for secret in ("rt-login-0123456789", "a.c.c", "acct-1"):
            self.assertNotIn(secret, blob)

    def test_the_token_host_is_the_one_the_credential_proxy_refreshes_at(self):
        from urllib.parse import urlsplit
        self.assertEqual(urlsplit(credproxy.TOKEN_URL).hostname, LOGIN_TOKEN_HOSTS["codex"])
        self.assertEqual(credproxy.LOGIN_UPSTREAM, "chatgpt.com")

    def test_the_token_host_comes_from_the_agent_not_from_a_preset(self):
        # An operator preset for a login that says nothing about hosts still gets the token host,
        # and one that names another host cannot redirect the refresh.
        d = self.home / "presets" / "codex"
        d.mkdir(parents=True, exist_ok=True)
        (d / "mine.toml").write_text('name = "mine"\nupstream = "https://chatgpt.com"\n'
                                     'path = "/backend-api/codex"\ncredentials = ["login"]\n')
        self.configure_login(preset="mine")
        self.assertEqual(derived_allowlist(resolve("codex", self.home, LIBEXEC)),
                         [r"^chatgpt\.com$", r"^auth\.openai\.com$"])

    def test_a_bad_login_file_is_refused_with_the_fix(self):
        for content, mode, word in ((None, 0o644, "chmod 600"), ("not json", 0o600, "nsight configure codex"),
                                    ("{}", 0o600, "nsight configure codex"),
                                    (json.dumps({"tokens": {"access_token": "x"}}), 0o600, "nsight configure codex")):
            f = self.configure_login(content=content, mode=mode)
            with self.assertRaises(ProviderError, msg=(content, mode)) as cm:
                resolve("codex", self.home, LIBEXEC)
            self.assertIn(word, str(cm.exception))
        f.unlink()
        with self.assertRaises(ProviderError) as cm:
            resolve("codex", self.home, LIBEXEC)
        self.assertIn("nsight configure codex", str(cm.exception))

    def test_a_login_for_claude_is_refused_even_if_a_preset_lists_it(self):
        d = self.home / "presets" / "claude"
        d.mkdir(parents=True, exist_ok=True)
        (d / "lg.toml").write_text('name = "lg"\nupstream = "https://x.example"\ncredentials = ["login"]\n')
        self.configure_login(agent="claude", preset="lg")
        with self.assertRaises(ProviderError) as cm:
            resolve("claude", self.home, LIBEXEC)
        self.assertIn("claude", str(cm.exception))
        self.assertIn("not supported", str(cm.exception))

    def test_resolve_refusals(self):
        with self.assertRaises(ProviderError) as cm:
            resolve("codex", self.home, LIBEXEC)
        self.assertIn("nsight configure codex", str(cm.exception))
        self.configure("claude", "nope", "api-key")
        with self.assertRaises(ProviderError) as cm:
            resolve("claude", self.home, LIBEXEC)
        self.assertIn("unknown preset", str(cm.exception))
        self.configure("claude", "gateway", "setup-token")
        with self.assertRaises(ProviderError) as cm:
            resolve("claude", self.home, LIBEXEC)
        self.assertIn("nsight configure claude", str(cm.exception))
        self.configure("claude", "anthropic", "login")
        with self.assertRaises(ProviderError) as cm:
            resolve("claude", self.home, LIBEXEC)
        self.assertIn("nsight configure claude", str(cm.exception))  # anthropic takes no login
        self.configure("claude", "gateway", "api-key")
        (self.home / "credentials/claude/secret").unlink()
        with self.assertRaises(ProviderError) as cm:
            resolve("claude", self.home, LIBEXEC)
        self.assertIn("nsight configure claude", str(cm.exception))
        self.configure("claude", "gateway", "api-key", secret="   ")
        with self.assertRaises(ProviderError) as cm:
            resolve("claude", self.home, LIBEXEC)
        self.assertIn("empty", str(cm.exception))

    def test_a_credential_file_readable_by_others_is_refused(self):
        for mode in (0o644, 0o640, 0o604):
            f = self.configure("claude", "gateway", "api-key", mode=mode)
            with self.assertRaises(ProviderError) as cm:
                resolve("claude", self.home, LIBEXEC)
            self.assertIn(str(f), str(cm.exception))
            self.assertIn("chmod 600", str(cm.exception))

    def test_a_selection_cannot_name_a_path_as_its_preset(self):
        self.configure("claude", "../../etc/passwd", "api-key")
        with self.assertRaises(ProviderError):
            resolve("claude", self.home, LIBEXEC)

    def test_hostile_values_round_trip_through_bash_source(self):
        for secret in ["a'b", 'a"b', "a$HOME`id`b", "a b#c", "line1\nline2", "a\\b", "-n", "a;b&c|d"]:
            text = render_env_file({"ANTHROPIC_API_KEY": secret})  # any variable the host renders
            with tempfile.TemporaryDirectory() as d:
                f = Path(d) / "provider.env"
                f.write_text(text)
                out = subprocess.run(
                    ["bash", "-c", 'set -a; source "$1"; printf %s "$ANTHROPIC_API_KEY"', "_", str(f)],
                    capture_output=True, text=True)
            self.assertEqual(out.stdout, secret, msg=repr(secret))

    def test_render_env_file_is_sorted_and_newline_terminated(self):
        self.assertEqual(render_env_file({"B": "2", "A": "1"}), "A=1\nB=2\n")

    def test_derived_allowlist_escapes_the_host(self):
        r = self.resolved("claude", "gateway", "api-key", "sk-abc12345")
        self.assertEqual(derived_allowlist(r), [r"^gateway\.example\.com$"])
        r = self.resolved("claude", "openrouter", "api-key", "sk-or-12345678")
        self.assertEqual(derived_allowlist(r), [r"^openrouter\.ai$"])


if __name__ == "__main__":
    unittest.main()
