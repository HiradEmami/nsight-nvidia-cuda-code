#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The nsight-provider host CLI: list, check, prepare and configure, run as subprocesses
against a temporary NSIGHT_HOME.
"""
import json
import os
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from tests.helpers import write_test_presets  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
CLI = REPO / "libexec" / "nsight-provider"
NAME = "demo-session"


class Cli(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        write_test_presets(self.home)
        (self.home / "sessions" / NAME).mkdir(parents=True)

    def run_cli(self, *args, stdin=""):
        env = {k: v for k, v in os.environ.items() if not k.startswith("NSIGHT_")}
        env["NSIGHT_HOME"] = str(self.home)
        return subprocess.run([sys.executable, str(CLI), *args], input=stdin, capture_output=True,
                              text=True, env=env, timeout=60)

    def configure(self, agent, preset, kind, secret):
        r = self.run_cli("configure", agent, "--preset", preset, "--credential", kind,
                         "--secret-stdin", stdin=secret + "\n")
        self.assertEqual(r.returncode, 0, r.stderr)

    # ---- prepare / check / list

    def test_presets_lists_the_names_of_an_agents_presets_one_per_line(self):
        r = self.run_cli("presets", "claude")
        self.assertEqual(r.returncode, 0, r.stderr)
        names = r.stdout.split()
        self.assertEqual(names, sorted(names))
        self.assertIn("gateway", names)  # the operator's own preset, from the fixture
        self.assertIn("anthropic", names)  # a shipped one

    def test_presets_refuses_a_name_that_is_not_an_agent(self):
        r = self.run_cli("presets", "gemini")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "")

    def test_prepare_writes_a_private_env_file_and_the_derived_allowlist(self):
        self.configure("claude", "gateway", "api-key", "sk-abc12345")
        r = self.run_cli("prepare", NAME, "claude")
        self.assertEqual(r.returncode, 0, r.stderr)
        env_file = self.home / "sessions" / NAME / "provider.env"
        self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)
        self.assertIn("ANTHROPIC_API_KEY=PLACEHOLDER-KEY-0123456789", env_file.read_text())
        self.assertIn("ANTHROPIC_BASE_URL=http://127.0.0.1:8201", env_file.read_text())
        self.assertEqual((self.home / "sessions" / NAME / "allowlist.derived").read_text(),
                         "^gateway\\.example\\.com$\n")
        self.assertNotIn("sk-abc12345", r.stdout + r.stderr)
        for f in (self.home / "sessions" / NAME).rglob("*"):
            if f.is_file():
                self.assertNotIn("sk-abc12345", f.read_text(), msg=f.name)  # the agent-side files hold no secret

    def test_a_codex_session_gets_its_provider_config_and_a_claude_session_does_not(self):
        import tomllib
        self.configure("codex", "gateway", "api-key", "k-123456789")
        self.assertEqual(self.run_cli("prepare", NAME, "codex").returncode, 0)
        toml = self.home / "sessions" / NAME / "codex.toml"
        self.assertEqual(stat.S_IMODE(toml.stat().st_mode), 0o644)
        self.assertEqual(tomllib.loads(toml.read_text())["model_provider"], "nsight")
        self.assertEqual((self.home / "sessions" / NAME / "provider.env").read_text(),
                         "NSIGHT_CODEX_KEY=PLACEHOLDER-KEY-0123456789\n")
        toml.unlink()
        self.configure("claude", "gateway", "api-key", "sk-abc12345")
        self.assertEqual(self.run_cli("prepare", NAME, "claude").returncode, 0)
        self.assertFalse(toml.exists())

    def test_prepare_writes_the_proxys_routes_file(self):
        import json
        self.configure("claude", "gateway", "api-key", "sk-abc12345")
        self.assertEqual(self.run_cli("prepare", NAME, "claude").returncode, 0)
        routes = self.home / "sessions" / NAME / "routes.json"
        self.assertEqual(stat.S_IMODE(routes.stat().st_mode), 0o644)
        (route,) = json.loads(routes.read_text())["routes"]
        self.assertEqual((route["name"], route["listen"], route["upstream_host"], route["secret_file"]),
                         ("claude", 8201, "gateway.example.com", "/credentials/claude/secret"))

    def test_prepare_replaces_a_stale_file_atomically_and_leaves_no_temp_files(self):
        self.configure("claude", "gateway", "api-key", "sk-abc12345")
        d = self.home / "sessions" / NAME
        (d / "provider.env").write_text("STALE_MARKER=1\n")
        self.assertEqual(self.run_cli("prepare", NAME, "claude").returncode, 0)
        self.assertNotIn("STALE_MARKER", (d / "provider.env").read_text())
        self.assertEqual(sorted(p.name for p in d.iterdir()), ["allowlist.derived", "env.d", "provider.env", "routes.json"])

    def test_check_names_the_agent_to_configure(self):
        self.configure("claude", "gateway", "api-key", "sk-abc12345")
        self.assertEqual(self.run_cli("check", "claude").returncode, 0)
        r = self.run_cli("check", "codex")
        self.assertEqual(r.returncode, 1)
        self.assertIn("nsight configure codex", r.stderr)

    def test_one_agents_missing_config_does_not_block_the_other(self):
        self.configure("claude", "gateway", "api-key", "sk-abc12345")
        self.assertEqual(self.run_cli("prepare", NAME, "claude").returncode, 0)
        r = self.run_cli("prepare", NAME, "codex")
        self.assertEqual(r.returncode, 1)
        self.assertIn("nsight configure codex", r.stderr)

    def test_prepare_refuses_an_unsafe_session_name_or_backend(self):
        self.configure("claude", "gateway", "api-key", "sk-abc12345")
        for args in (("../x", "claude"), ("Bad", "claude"), ("a/b", "claude"), (NAME, "other"),
                     (NAME,), ()):
            r = self.run_cli("prepare", *args)
            self.assertEqual(r.returncode, 2, msg=repr(args))
        self.assertEqual(self.run_cli("bogus").returncode, 2)
        self.assertEqual(self.run_cli().returncode, 2)

    def test_prepare_requires_the_session_directory_and_refuses_a_symlink_to_one(self):
        self.configure("claude", "gateway", "api-key", "sk-abc12345")
        r = self.run_cli("prepare", "no-such-session", "claude")
        self.assertEqual(r.returncode, 1)
        elsewhere = self.home / "elsewhere"
        elsewhere.mkdir()
        os.symlink(elsewhere, self.home / "sessions" / "linked-session")
        r = self.run_cli("prepare", "linked-session", "claude")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_an_old_python_gets_a_clear_message(self):
        old = "/usr/bin/python3"
        if not os.path.exists(old) or subprocess.run(
                [old, "-c", "import sys; sys.exit(sys.version_info >= (3, 11))"]).returncode != 0:
            self.skipTest("no python older than 3.11 at %s" % old)
        r = subprocess.run([old, str(CLI), "check", "claude"], capture_output=True, text=True,
                           env={"NSIGHT_HOME": str(self.home), "PATH": "/usr/bin:/bin"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("Python 3.11", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_help_works(self):
        self.assertEqual(self.run_cli("--help").returncode, 0)

    # ---- configure

    def test_configure_writes_selection_and_a_private_credential(self):
        r = self.run_cli("configure", "claude", "--preset", "gateway", "--credential", "api-key",
                         "--secret-stdin", stdin="sk-abc12345\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(tomllib.loads((self.home / "provider/claude.toml").read_text()),
                         {"preset": "gateway", "credential": "api-key"})
        secret = self.home / "credentials/claude/secret"
        self.assertEqual(secret.read_text().strip(), "sk-abc12345")
        self.assertEqual(stat.S_IMODE(secret.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(secret.parent.stat().st_mode), 0o700)
        self.assertNotIn("sk-abc12345", r.stdout + r.stderr)

    def test_reconfigure_keeps_the_existing_secret_for_the_same_upstream_when_none_is_given(self):
        self.configure("claude", "gateway", "api-key", "sk-abc12345")
        r = self.run_cli("configure", "claude", "--preset", "gateway", "--credential", "api-key",
                         "--secret-stdin", stdin="\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("credential kept", r.stdout)
        self.assertEqual((self.home / "credentials/claude/secret").read_text().strip(), "sk-abc12345")

    def test_reconfigure_to_another_upstream_requires_a_new_secret(self):
        self.configure("claude", "gateway", "api-key", "sk-abc12345")
        r = self.run_cli("configure", "claude", "--preset", "anthropic", "--credential", "api-key",
                         "--secret-stdin", stdin="\n")
        self.assertEqual(r.returncode, 1)
        self.assertIn("api.anthropic.com", r.stderr)
        self.assertEqual(tomllib.loads((self.home / "provider/claude.toml").read_text())["preset"],
                         "gateway")
        r = self.run_cli("configure", "claude", "--preset", "anthropic", "--credential", "api-key",
                         "--secret-stdin", stdin="sk-new12345\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("credential stored", r.stdout)
        self.assertEqual((self.home / "credentials/claude/secret").read_text().strip(), "sk-new12345")

    def test_reconfigure_to_another_kind_of_credential_requires_a_new_secret(self):
        self.configure("claude", "anthropic", "api-key", "sk-abc12345")
        r = self.run_cli("configure", "claude", "--preset", "anthropic", "--credential",
                         "setup-token", "--secret-stdin", stdin="\n")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(tomllib.loads((self.home / "provider/claude.toml").read_text())["credential"],
                         "api-key")

    def test_configure_help_prints_the_user_usage_and_succeeds(self):
        for agent in ("claude", "codex"):
            r = self.run_cli("configure", agent, "--help")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("usage: nsight configure %s " % agent, r.stdout)
            self.assertIn("--secret-stdin", r.stdout)
            self.assertNotIn("nsight-provider", r.stdout)
        self.assertFalse((self.home / "provider").exists())

    def test_configure_names_an_unknown_option(self):
        r = self.run_cli("configure", "claude", "--bogus")
        self.assertEqual(r.returncode, 2)
        self.assertIn("unknown option '--bogus'", r.stderr)
        self.assertIn("usage: nsight configure claude", r.stderr)

    def test_configure_with_no_secret_and_none_existing_is_refused(self):
        r = self.run_cli("configure", "claude", "--preset", "gateway", "--credential", "api-key",
                         "--secret-stdin", stdin="\n")
        self.assertEqual(r.returncode, 1)
        self.assertFalse((self.home / "provider/claude.toml").exists())

    def test_configure_refuses_login_an_unknown_preset_and_a_credential_the_preset_lacks(self):
        for preset, kind in (("anthropic", "login"), ("nope", "api-key"), ("gateway", "setup-token"),
                             ("../x", "api-key")):
            r = self.run_cli("configure", "claude", "--preset", preset, "--credential", kind,
                             "--secret-stdin", stdin="sk-abc12345\n")
            self.assertEqual(r.returncode, 1, msg=(preset, kind))
            self.assertFalse((self.home / "provider/claude.toml").exists(), msg=(preset, kind))
        self.assertFalse((self.home / "credentials").exists())

    def test_configure_tightens_a_loose_credential_directory(self):
        d = self.home / "credentials" / "claude"
        d.mkdir(parents=True)
        os.chmod(d, 0o755)
        self.configure("claude", "gateway", "api-key", "sk-abc12345")
        self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)

    def test_a_flag_without_its_value_is_refused_not_prompted_for(self):
        for flag in ("--preset", "--credential"):
            r = self.run_cli("configure", "claude", flag)
            self.assertEqual(r.returncode, 2, flag)
            self.assertIn(flag, r.stderr)

    @unittest.skipIf(os.geteuid() == 0, "nsight configure refuses to run as root")
    def test_nsight_configure_dispatches_claude_and_codex_to_nsight_provider(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("NSIGHT_")}
        env["NSIGHT_HOME"] = str(self.home)
        r = subprocess.run([sys.executable, str(REPO / "libexec/nsight-configure"), "codex", "--preset", "gateway",
                            "--credential", "api-key", "--secret-stdin"], input="k-123456789\n",
                           capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(tomllib.loads((self.home / "provider/codex.toml").read_text())["preset"], "gateway")

    # ---- configure codex --credential login (device auth in a throwaway container)

    FAKE_PODMAN = """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
open(os.environ["FAKE_PODMAN_LOG"], "a").write(json.dumps(args) + "\\\\n")
mount = next(a for i, a in enumerate(args) if args[i - 1] == "-v").split(":")[0]
mode = os.environ.get("FAKE_LOGIN", "ok")
if mode == "ok":
    json.dump({"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "tokens": {
        "id_token": "id.tok.en", "access_token": "acc.ess.tok-0123456789",
        "refresh_token": "rt-fake-login-0123456789", "account_id": "acct-fake"},
        "last_refresh": "2026-11-13T00:00:00Z"}, open(os.path.join(mount, "auth.json"), "w"))
    open(os.path.join(mount, "other-file"), "w").write("x")
elif mode == "apikey":
    json.dump({"auth_mode": "apikey", "OPENAI_API_KEY": "sk-not-a-login-0123456789"},
              open(os.path.join(mount, "auth.json"), "w"))
elif mode == "fail":
    open(os.path.join(mount, "auth.json"), "w").write("{}")
    sys.exit(3)
sys.exit(0)
"""

    def login(self, mode="ok", extra_args=(), path_has_podman=True):
        scratch = tempfile.TemporaryDirectory()  # one per call: nothing leaks between tests
        self.addCleanup(scratch.cleanup)
        bindir = Path(scratch.name) / "bin"
        bindir.mkdir()
        if path_has_podman:
            (bindir / "podman").write_text(self.FAKE_PODMAN.replace("\\\\n", "\\n"))
            (bindir / "podman").chmod(0o755)
        log = Path(scratch.name) / "podman.log"
        env = {k: v for k, v in os.environ.items() if not k.startswith("NSIGHT_")}
        # Without the fake, PATH is the empty bindir alone: the host's own podman, wherever it
        # is installed, is never found. The fake's #!/usr/bin/env python3 needs the system dirs.
        env.update(NSIGHT_HOME=str(self.home), FAKE_LOGIN=mode, FAKE_PODMAN_LOG=str(log),
                   PATH="%s:/usr/bin:/bin" % bindir if path_has_podman else str(bindir))
        r = subprocess.run([sys.executable, str(CLI), "configure", "codex", "--preset", "chatgpt",
                            "--credential", "login", *extra_args], capture_output=True, text=True, env=env,
                           timeout=60)
        calls = [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []
        if log.exists():
            log.unlink()
        return r, calls

    def test_the_login_container_is_confined_as_the_agent_is(self):
        r, calls = self.login()
        self.assertEqual(r.returncode, 0, r.stderr)
        flags = REPO / "libexec" / "nsight-agent-flags"
        want = [subprocess.run([str(flags), *a], capture_output=True, text=True, check=True)
                .stdout.splitlines() for a in (["pod"], ["container"], ["image", "agent"])]
        call = calls[0]
        for flag in want[0] + want[1]:
            self.assertIn(flag, call)
        self.assertIn("--cap-drop=ALL", call)
        self.assertIn("--security-opt=no-new-privileges", call)
        self.assertEqual(call[call.index("--entrypoint") + 2], want[2][0])

    def test_login_runs_device_auth_in_a_container_and_installs_the_login_privately(self):
        r, calls = self.login()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([c[0] for c in calls], ["run", "rm"])  # and the container is removed afterwards
        call, rm = calls
        self.assertEqual(rm[:2], ["rm", "-f"])
        self.assertEqual(rm[2], call[call.index("--name") + 1])
        self.assertEqual(call[0], "run")
        self.assertIn("--rm", call)
        self.assertIn("--entrypoint", call)
        self.assertEqual(call[call.index("--entrypoint") + 1], "codex")
        self.assertIn("CODEX_HOME=/login", call)
        self.assertEqual(call[-2:], ["login", "--device-auth"])
        self.assertIn('cli_auth_credentials_store="file"', call)
        auth = self.home / "credentials/codex/auth.json"
        self.assertEqual(json.loads(auth.read_text())["tokens"]["account_id"], "acct-fake")
        self.assertEqual(stat.S_IMODE(auth.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(auth.parent.stat().st_mode), 0o700)
        self.assertEqual(tomllib.loads((self.home / "provider/codex.toml").read_text()),
                         {"preset": "chatgpt", "credential": "login"})
        for word in ("rt-fake-login", "acc.ess.tok", "acct-fake"):
            self.assertNotIn(word, r.stdout + r.stderr)
        self.assertEqual(sorted(p.name for p in auth.parent.iterdir()), [".auth.json.lock", "auth.json"])  # nothing else came along
        self.assertFalse([p for p in self.home.iterdir() if p.name.startswith(".login")])  # throwaway dir gone

    def test_a_failed_or_incomplete_login_installs_nothing_and_leaves_no_temp_dir(self):
        for mode in ("fail", "apikey", "none"):
            r, _ = self.login(mode)
            self.assertEqual(r.returncode, 1, msg=mode)
            self.assertFalse((self.home / "credentials/codex/auth.json").exists(), msg=mode)
            self.assertFalse((self.home / "provider/codex.toml").exists(), msg=mode)
            self.assertFalse([p for p in self.home.iterdir() if p.name.startswith(".login")], msg=mode)
            self.assertNotIn("sk-not-a-login", r.stdout + r.stderr)

    def test_a_failed_login_keeps_the_login_that_was_already_there(self):
        r, _ = self.login()
        self.assertEqual(r.returncode, 0)
        before = (self.home / "credentials/codex/auth.json").read_text()
        r, _ = self.login("fail")
        self.assertEqual(r.returncode, 1)
        self.assertEqual((self.home / "credentials/codex/auth.json").read_text(), before)

    def test_login_without_podman_says_what_is_missing(self):
        r, calls = self.login("ok", path_has_podman=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("podman is needed to run the Codex login", r.stderr)
        self.assertIn("it is not on PATH", r.stderr)
        self.assertEqual(calls, [])

    def test_login_takes_no_secret_on_stdin(self):
        r, calls = self.login("ok", extra_args=("--secret-stdin",))
        self.assertEqual(r.returncode, 1)
        self.assertEqual(calls, [])

    def test_configure_an_agent_does_not_touch_the_other(self):
        self.configure("claude", "gateway", "api-key", "sk-abc12345")
        self.configure("codex", "gateway", "api-key", "k-123456789")
        self.assertEqual((self.home / "credentials/claude/secret").read_text().strip(), "sk-abc12345")
        self.assertEqual((self.home / "credentials/codex/secret").read_text().strip(), "k-123456789")


if __name__ == "__main__":
    unittest.main()
