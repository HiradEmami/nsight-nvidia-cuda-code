#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""bin/nsight's launch wiring for the provider: _require_provider and _pod_start (which runs
`nsight-provider prepare` before the pod exists, mounts the derived allowlist and gives the proxy
its resource limits), and the proxy entrypoint's allowlist assembly.
"""
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from tests.helpers import bash_functions

REPO = Path(__file__).resolve().parent.parent


class Launch(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.home = self.base / "home"
        (self.home / "sessions" / "demo-session").mkdir(parents=True)
        self.log = self.base / "log"
        self.fake = self.base / "libexec"
        self.fake.mkdir()
        # A nsight-provider that records its arguments; exits $PREPARE_RC for prepare.
        tool = self.fake / "nsight-provider"
        tool.write_text('#!/bin/sh\necho "nsight-provider $*" >> "$LOG"\n'
                        '[ "$1" = prepare ] && exit "${PREPARE_RC:-0}"\n'
                        '[ "$1" = check ] && { [ "$2" = "${CONFIGURED:-}" ] && exit 0; '
                        'echo "nsight-provider: $2 has no provider configured; run \'nsight configure $2\'" >&2; exit 1; }\n'
                        'exit 0\n')
        tool.chmod(0o755)
        # A nsight-pod-limits that prints $LIMITS (one flag per line) and exits $LIMITS_RC.
        limits = self.fake / "nsight-pod-limits"
        limits.write_text('#!/bin/sh\nprintf "%s" "${LIMITS:-}"\nexit "${LIMITS_RC:-0}"\n')
        limits.chmod(0o755)
        (self.fake / "nsight-hostrec").symlink_to(REPO / "libexec" / "nsight-hostrec")

    def bash(self, body, **env):
        src = ("set -euo pipefail\nNSIGHT_HOME=%s\nLIBEXEC_DIR=%s\nIMAGE_PROXY=proxy-image\nLOG=%s\nexport LOG\n"
               'die() { echo "nsight: $*" >&2; exit 1; }\n'
               'podman() { echo "podman $*" >> "$LOG"; case "$*" in *"test -f /run/credproxy/ready"*) '
               '[ -z "${NEVER_READY:-}" ]; return;; *memory.max*) echo "${MEMORY_MAX:-}";; '
               '"exec "*) echo DROP;; esac; }\n'
               "_load_flags() { :; }\n_pod_teardown() { echo teardown >> \"$LOG\"; }\n"
               '_save_egress() { if [ -n "${LOG_SAVES:-}" ]; then echo "save $*" >> "$LOG"; fi; }\n'
               '_session_backend() { echo "${BACKEND:-claude}"; }\n'
               % (self.home, self.fake, self.log))
        src += bash_functions("_require_provider", "_hostrec", "_pod_start", "_load_limits",
                         "_check_limits_applied") + "\n" + body
        e = {**os.environ, **env}
        return subprocess.run(["bash", "-c", src], capture_output=True, text=True, env=e, timeout=30)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_require_provider_names_the_agent(self):
        r = self.bash("_require_provider codex", CONFIGURED="claude")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("nsight configure codex", r.stderr)
        r = self.bash("_require_provider claude", CONFIGURED="claude")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_pod_start_prepares_the_sessions_provider_before_the_pod_and_mounts_the_allowlist(self):
        r = self.bash("_pod_start demo-session", BACKEND="codex")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertEqual(calls[0], "nsight-provider prepare demo-session codex")
        self.assertTrue(calls[1].startswith("podman pod create --name nsight-demo-session"), calls[1])
        run = next(c for c in calls if c.startswith("podman run"))
        self.assertIn("-v %s/sessions/demo-session/allowlist.derived:/etc/tinyproxy/allowlist.derived:ro"
                      % self.home, run)

    def test_the_proxy_container_alone_gets_the_routes_and_the_credentials(self):
        r = self.bash("_pod_start demo-session", BACKEND="codex")
        self.assertEqual(r.returncode, 0, r.stderr)
        run = next(c for c in self.calls() if c.startswith("podman run"))
        self.assertIn("-v %s/sessions/demo-session/routes.json:/etc/credproxy/routes.json:ro" % self.home, run)
        self.assertIn("-v %s/credentials/codex:/credentials/codex:ro" % self.home, run)
        self.assertNotIn("/credentials/claude", run)  # only the session's agent

    def test_an_integrations_credentials_are_mounted_into_the_proxy_only_when_a_route_reads_them(self):
        routes = self.home / "sessions" / "demo-session" / "routes.json"
        routes.write_text(json.dumps({"routes": [{"name": "claude", "auth": {"header": "x-api-key"}}]}))
        self.assertEqual(self.bash("_pod_start demo-session", BACKEND="claude").returncode, 0)
        run = next(c for c in self.calls() if c.startswith("podman run"))
        self.assertNotIn("/credentials/svc", run)
        self.log.unlink()
        routes.write_text(json.dumps({"routes": [{"name": "claude", "auth": {"header": "x-api-key"}},
                                                 {"name": "svc", "auth": {"kind": "client_credentials"},
                                                  "credentials_file": "/credentials/svc/account.json"}]}, indent=2))
        self.assertEqual(self.bash("_pod_start demo-session", BACKEND="claude").returncode, 0)
        run = next(c for c in self.calls() if c.startswith("podman run"))
        self.assertIn("-v %s/credentials/svc:/credentials/svc:ro" % self.home, run)

    def test_the_providers_own_directory_is_mounted_once_even_when_its_route_names_a_file_there(self):
        routes = self.home / "sessions" / "demo-session" / "routes.json"
        routes.write_text(json.dumps({"routes": [{"name": "codex", "auth": {"kind": "oauth"},
                                                  "credentials_file": "/credentials/codex/auth.json"}]}, indent=2))
        self.assertEqual(self.bash("_pod_start demo-session", BACKEND="codex").returncode, 0)
        run = next(c for c in self.calls() if c.startswith("podman run"))
        self.assertEqual(run.count(":/credentials/codex:"), 1, run)

    def test_a_login_credential_is_mounted_writable_because_the_proxy_rewrites_it(self):
        routes = self.home / "sessions" / "demo-session" / "routes.json"
        routes.write_text(json.dumps({"routes": [{"name": "codex", "auth": {"kind": "oauth"}}]},
                                     indent=2))
        self.assertEqual(self.bash("_pod_start demo-session", BACKEND="codex").returncode, 0)
        run = next(c for c in self.calls() if c.startswith("podman run"))
        self.assertIn("-v %s/credentials/codex:/credentials/codex:rw" % self.home, run)
        self.log.unlink()
        routes.write_text(json.dumps({"routes": [{"name": "codex", "auth": {"header": "x-api-key"}}]}, indent=2))
        self.assertEqual(self.bash("_pod_start demo-session", BACKEND="codex").returncode, 0)
        run = next(c for c in self.calls() if c.startswith("podman run"))
        self.assertIn("-v %s/credentials/codex:/credentials/codex:ro" % self.home, run)

    def test_pod_start_waits_for_the_proxy_to_be_ready_and_fails_if_it_never_is(self):
        r = self.bash("_pod_start demo-session")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("podman exec nsight-demo-session-proxy test -f /run/credproxy/ready", self.calls())
        self.log.unlink()
        r = self.bash("_pod_start demo-session", NEVER_READY="1")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("credproxy", r.stderr)
        self.assertIn("teardown", self.calls())

    def test_the_review_pod_uses_the_sessions_provider_files(self):
        r = self.bash("_pod_start demo-session-review demo-session", BACKEND="claude")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertEqual(calls[0], "nsight-provider prepare demo-session claude --review")  # its proxy is not counted
        self.assertTrue(calls[1].startswith("podman pod create --name nsight-demo-session-review"))
        run = next(c for c in calls if c.startswith("podman run"))
        self.assertIn("%s/sessions/demo-session/allowlist.derived:" % self.home, run)

    def test_the_session_proxy_gets_the_counters_directory_read_write(self):
        r = self.bash("_pod_start demo-session", BACKEND="claude")
        self.assertEqual(r.returncode, 0, r.stderr)
        run = next(c for c in self.calls() if c.startswith("podman run"))
        self.assertIn("-v %s/sessions/demo-session/meters/inference:/var/lib/nsight-counters:rw" % self.home, run)
        self.assertIn("-v %s/sessions/demo-session/routes.json:/etc/credproxy/routes.json:ro" % self.home, run)

    def test_the_review_proxy_gets_no_counters_mount(self):
        r = self.bash("_pod_start demo-session-review demo-session", BACKEND="claude")
        self.assertEqual(r.returncode, 0, r.stderr)
        run = next(c for c in self.calls() if c.startswith("podman run"))
        self.assertNotIn("nsight-counters", run)
        self.assertNotIn("/meters", run)
        # Its own routes file, so a review never rewrites the session proxy's.
        self.assertIn("-v %s/sessions/demo-session/routes.review.json:/etc/credproxy/routes.json:ro"
                      % self.home, run)
        self.assertNotIn("demo-session/routes.json:", run)

    def test_the_review_proxy_reads_a_login_and_integration_credentials_from_its_own_routes(self):
        d = self.home / "sessions" / "demo-session"
        (d / "routes.review.json").write_text(json.dumps(
            {"routes": [{"name": "codex", "auth": {"kind": "oauth"}},
                        {"name": "svc", "auth": {"kind": "client_credentials"},
                         "credentials_file": "/credentials/svc/account.json"}]}, indent=2))
        r = self.bash("_pod_start demo-session-review demo-session", BACKEND="codex")
        self.assertEqual(r.returncode, 0, r.stderr)
        run = next(c for c in self.calls() if c.startswith("podman run"))
        self.assertIn("-v %s/credentials/codex:/credentials/codex:rw" % self.home, run)
        self.assertIn("-v %s/credentials/svc:/credentials/svc:ro" % self.home, run)

    def test_a_pod_left_behind_has_its_egress_logs_kept_before_it_is_replaced(self):
        r = self.bash("_pod_start demo-session-review demo-session", LOG_SAVES="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertEqual(calls[1], "save nsight-demo-session-review demo-session")
        self.assertTrue(calls[2].startswith("podman pod create --name nsight-demo-session-review"))

    def test_the_proxy_gets_its_resource_limits(self):
        r = self.bash("_pod_start demo-session", LIMITS="--memory=512m\n--pids-limit=256\n",
                      MEMORY_MAX=str(512 << 20))
        self.assertEqual(r.returncode, 0, r.stderr)
        run = next(c for c in self.calls() if c.startswith("podman run"))
        self.assertIn("--cap-add NET_ADMIN --memory=512m --pids-limit=256 ", run)
        self.assertNotIn("warning", r.stderr)

    def test_a_memory_limit_the_host_did_not_apply_is_warned_about(self):
        for memory_max in ("max", str(8 << 30), ""):  # no limit; the parent's; unreadable
            r = self.bash("_pod_start demo-session", LIMITS="--memory=512m\n", MEMORY_MAX=memory_max)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("did not apply the pod's resource limits", r.stderr)

    def test_a_memory_limit_rounded_down_to_a_page_is_applied(self):
        r = self.bash("_pod_start demo-session", LIMITS="--memory=4097k\n",
                      MEMORY_MAX=str(4096 << 10))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("warning", r.stderr)

    def test_no_memory_limit_is_not_checked(self):
        r = self.bash("_pod_start demo-session", LIMITS="--pids-limit=256\n", MEMORY_MAX="max")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("warning", r.stderr)

    def test_a_bad_limits_config_starts_no_container(self):
        r = self.bash("_pod_start demo-session", LIMITS_RC="1")
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse([c for c in self.calls() if c.startswith("podman run")])

    def test_a_failed_prepare_starts_no_pod(self):
        r = self.bash("_pod_start demo-session", PREPARE_RC="1")
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse([c for c in self.calls() if c.startswith("podman")])


class ProxyEntrypoint(unittest.TestCase):
    """The allowlist-building lines of harness/images/proxy/entrypoint.sh, run against a
    temporary directory in place of /etc/tinyproxy."""

    def assemble(self, files):
        text = (REPO / "harness/images/proxy/entrypoint.sh").read_text()
        head = text.split("# Start tinyproxy", 1)[0]
        with tempfile.TemporaryDirectory() as d:
            for name, content in files.items():
                (Path(d) / name).write_text(content)
            r = subprocess.run(["sh", "-c", head.replace("/etc/tinyproxy", d) + "\ntrue"],
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            return (Path(d) / "allowlist").read_text()

    def test_the_derived_allowlist_is_appended_when_present(self):
        out = self.assemble({"allowlist.operator": "^op$\n",
                             "allowlist.derived": "^derived\\.example$\n"})
        self.assertEqual(out, "^op$\n^derived\\.example$\n")

    def start_tinyproxy(self, writes_pid_at):
        """The lines that start tinyproxy, with its pid file in a temporary directory, a tinyproxy
        that does nothing, and a sleep that returns at once and, on its WRITES_PID_AT-th call (0:
        never), writes the pid file. Returns (exit code, stdout, stderr); stdout is the pid read."""
        text = (REPO / "harness/images/proxy/entrypoint.sh").read_text()
        start = text[text.index("# Start tinyproxy"):text.index("TINYPROXY_UID=")]
        with tempfile.TemporaryDirectory() as d:
            stubs = ('tinyproxy() { :; }\nn=0\nsleep() { n=$((n + 1)); '
                     '[ "$n" = %d ] && echo 4242 > %s/tinyproxy.pid; :; }\n' % (writes_pid_at, d))
            script = "set -eu\n" + stubs + start.replace("/run/tinyproxy", d) + 'echo "$TINYPROXY_PID"\n'
            r = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=30)
        return r.returncode, r.stdout, r.stderr

    def test_the_tinyproxy_pid_is_read_once_its_pid_file_is_written(self):
        self.assertEqual(self.start_tinyproxy(writes_pid_at=3)[:2], (0, "4242\n"))

    def test_a_tinyproxy_that_writes_no_pid_file_stops_the_entrypoint(self):
        code, out, err = self.start_tinyproxy(writes_pid_at=0)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("tinyproxy wrote no pid file", err)

    def test_credproxy_starts_only_after_the_egress_rule_is_installed(self):
        # `nsight` treats credproxy's ready file as "the proxy container is ready, egress is locked".
        text = (REPO / "harness/images/proxy/entrypoint.sh").read_text()
        self.assertLess(text.index("iptables -A OUTPUT -j DROP"), text.index("credproxy.py"))

    def test_a_stop_signal_reaches_credproxy_and_waits_for_it(self):
        # The supervising loop of the entrypoint, with a sleeping stand-in for tinyproxy and a
        # credproxy stand-in that takes a moment to finish on TERM (credproxy flushes its counters).
        text = (REPO / "harness/images/proxy/entrypoint.sh").read_text()
        loop = text[text.index("# Stop if either service dies"):]
        with tempfile.TemporaryDirectory() as d:
            flushed = Path(d) / "flushed"
            for sh in ("sh", "dash"):
                if sh == "dash" and not Path("/bin/dash").exists():
                    continue
                with self.subTest(shell=sh):
                    # Each shell writes a marker once its TERM trap is set; the test signals
                    # only after both.
                    ready = [Path(d) / "child-trapped", Path(d) / "loop-trapped"]
                    for f in ready:
                        f.unlink(missing_ok=True)
                    script = ("set -eu\nTP=%d\n" % os.getpid() +
                              "sh -c 'trap \"sleep 0.2; echo done > %s; exit 0\" TERM; : > %s; i=0; "
                              "while [ $i -lt 200 ]; do sleep 0.05; i=$((i+1)); done' &\n"
                              "CREDPROXY_PID=$!\necho $CREDPROXY_PID > %s/pid\n" % (flushed, ready[0], d))
                    script += "TINYPROXY_PID=$TP\n" + loop.replace("/var/log/tinyproxy", d) \
                                  .replace("trap stop TERM INT\n", "trap stop TERM INT\n: > %s\n" % ready[1])
                    self.assertIn(": > %s" % ready[1], script)
                    p = subprocess.Popen([sh, "-c", script], stderr=subprocess.DEVNULL)
                    try:
                        deadline = time.monotonic() + 10
                        while not all(f.exists() for f in ready):
                            self.assertLess(time.monotonic(), deadline, "a TERM trap was never set")
                            time.sleep(0.02)
                        p.terminate()
                        self.assertEqual(p.wait(timeout=10), 0)
                        # credproxy finished (flushed its counters) before PID 1 left
                        self.assertTrue(flushed.exists())
                        self.assertEqual(flushed.read_text(), "done\n")
                        flushed.unlink()
                    finally:
                        p.kill()
                        p.wait()
                        try:
                            os.kill(int((Path(d) / "pid").read_text()), 9)
                        except (OSError, ValueError):
                            pass

    def test_with_neither_the_allowlist_is_empty(self):
        self.assertEqual(self.assemble({}), "")



class ClaudeKeyApproval(unittest.TestCase):
    """The agent entrypoint pre-approves the session's key so Claude Code does not ask about a "custom API
    key". Claude Code recognises a key by its last 20 characters (key.trim().slice(-20))."""

    def inject(self, key, existing=None):
        text = (REPO / "harness/images/agent/entrypoint.sh").read_text()
        snippet = text.split("python3 - \"$PWD\" <<'PYEOF'\n", 1)[1].split("\nPYEOF", 1)[0]
        with tempfile.TemporaryDirectory() as d:
            claude_json = Path(d) / ".claude.json"
            claude_json.write_text(json.dumps(existing if existing is not None else {}))
            env = {"PATH": os.environ["PATH"]}
            if key is not None:
                env["ANTHROPIC_API_KEY"] = key
            script = snippet.replace("/home/nsight-user/.claude.json", str(claude_json))
            for _ in range(2):  # twice: a restart must not add it again
                r = subprocess.run(["python3", "-c", script, "/home/nsight-user/.nsight-sessions/s1"], capture_output=True,
                                   text=True, env=env, timeout=30)
                self.assertEqual(r.returncode, 0, r.stderr)
            return json.loads(claude_json.read_text())

    def test_the_placeholder_is_approved_by_its_last_20_characters(self):
        d = self.inject("PLACEHOLDER-KEY-0123456789")
        self.assertEqual(d["customApiKeyResponses"]["approved"], ["OLDER-KEY-0123456789"])
        self.assertEqual(d["customApiKeyResponses"]["rejected"], [])

    def test_a_long_key_and_whitespace_are_fingerprinted_the_same_way(self):
        key = "sk-ant-api03-" + "x" * 60 + "END-OF-THE-KEY-12345"
        self.assertEqual(self.inject(key + "\n")["customApiKeyResponses"]["approved"], ["END-OF-THE-KEY-12345"])

    def test_the_session_is_trusted_and_other_settings_survive(self):
        d = self.inject("PLACEHOLDER-KEY-0123456789", {"theme": "dark", "projects": {"/other": {"x": 1}}})
        self.assertEqual(d["theme"], "dark")
        self.assertEqual(d["projects"]["/other"], {"x": 1})
        self.assertTrue(d["projects"]["/home/nsight-user/.nsight-sessions/s1"]["hasTrustDialogAccepted"])

    def test_without_an_api_key_nothing_is_approved(self):
        self.assertNotIn("customApiKeyResponses", self.inject(None))


if __name__ == "__main__":
    unittest.main()
