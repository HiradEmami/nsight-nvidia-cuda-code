#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""libexec/nsight_status.py: the rows `nsight configure` shows (Host, Model providers, GPU substrates,
Services), what each integration's status executable may say, and the readiness line.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "libexec"))
import nsight_integrations  # noqa: E402
import nsight_status as cs  # noqa: E402


def script(path, body):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


def say(**fields):
    return "cat <<'EOF'\n%s\nEOF\n" % json.dumps(fields)


class Tmp(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)


class RunStatus(Tmp):
    def test_valid_json_is_returned_with_defaults(self):
        p = script(self.base / "s", say(state="ok", summary="saved"))
        self.assertEqual(cs.run_status(p, self.base), {"state": "ok", "summary": "saved",
                                                       "next": ""})

    def test_the_status_is_run_with_no_arguments(self):
        p = script(self.base / "s", 'printf \'{"state":"ok","summary":"args:%s"}\' "$*"\n')
        self.assertEqual(cs.run_status(p, self.base)["summary"], "args:")

    def test_a_status_that_still_says_verified_is_read_and_the_field_dropped(self):
        p = script(self.base / "s", say(state="ok", summary="saved", verified=True))
        self.assertEqual(cs.run_status(p, self.base),
                         {"state": "ok", "summary": "saved", "next": ""})

    def test_the_status_gets_nsight_home(self):
        p = script(self.base / "s", 'printf \'{"state":"ok","summary":"%s"}\' "$NSIGHT_HOME"\n')
        self.assertEqual(cs.run_status(p, self.base)["summary"], str(self.base))

    def test_garbage_is_broken(self):
        p = script(self.base / "s", "echo not json\necho oops >&2\nexit 3\n")
        r = cs.run_status(p, self.base)
        self.assertEqual(r["state"], "broken")
        self.assertTrue(r["summary"].startswith("status failed"), r)
        self.assertIn("oops", r["summary"])

    def test_output_that_is_not_utf8_is_broken_not_a_crash(self):
        for body in ("printf '\\377\\376 bad'\n", "printf '\\377\\376 bad' >&2\nexit 3\n"):
            p = script(self.base / "s", body)
            r = cs.run_status(p, self.base)
            self.assertEqual(r["state"], "broken", body)
            self.assertIn("status failed", r["summary"])

    def test_a_status_is_given_fifteen_seconds(self):
        seen = {}

        def runner(cmd, **kw):
            seen["timeout"] = kw["timeout"]
            return Result(0, '{"state": "ok", "summary": "s"}')
        cs.run_status(self.base / "s", self.base, runner=runner)
        self.assertEqual(seen["timeout"], 15)

    def test_a_hang_is_broken(self):
        p = script(self.base / "s", "sleep 5\n")
        r = cs.run_status(p, self.base, timeout=0.5)
        self.assertEqual(r["state"], "broken")
        self.assertIn("status failed", r["summary"])

    def test_an_unknown_state_is_broken(self):
        p = script(self.base / "s", say(state="maybe", summary="x"))
        self.assertEqual(cs.run_status(p, self.base)["state"], "broken")

    def test_a_missing_summary_is_broken(self):
        p = script(self.base / "s", say(state="ok"))
        self.assertEqual(cs.run_status(p, self.base)["state"], "broken")

    def test_next_and_summary_are_one_clean_line(self):
        p = script(self.base / "s", say(state="unset", summary="a\nb\x1b[31mred", next="x\ny\x07"))
        r = cs.run_status(p, self.base)
        for key in ("summary", "next"):
            self.assertNotRegex(r[key], r"[\x00-\x1f\x7f]")
        self.assertIn("red", r["summary"])

    def test_a_valid_answer_wins_over_the_exit_code(self):
        p = script(self.base / "s", say(state="broken", summary="no") + "exit 1\n")
        self.assertEqual(cs.run_status(p, self.base)["state"], "broken")
        self.assertEqual(cs.run_status(p, self.base)["summary"], "no")


class ProviderRows(Tmp):
    def test_nothing_configured_is_unset_with_the_command(self):
        rows = cs.provider_rows(self.base)
        self.assertEqual([(r.name, r.state, r.next) for r in rows],
                         [("claude", "unset", "nsight configure claude"),
                          ("codex", "unset", "nsight configure codex")])
        self.assertTrue(all(r.group == "Model providers" for r in rows))

    def test_a_chosen_provider_with_a_credential_is_ok(self):
        (self.base / "provider").mkdir()
        (self.base / "provider" / "claude.toml").write_text(
            'preset = "anthropic"\ncredential = "api-key"\n')
        d = self.base / "credentials" / "claude"
        d.mkdir(parents=True, mode=0o700)
        (d / "secret").write_text("sk-test\n")
        (d / "secret").chmod(0o600)
        row = cs.provider_rows(self.base)[0]
        self.assertEqual((row.state, row.summary, row.change),
                         ("ok", "anthropic / api-key", "nsight configure claude"))

    def test_a_credential_others_can_read_is_broken(self):
        (self.base / "provider").mkdir()
        (self.base / "provider" / "claude.toml").write_text(
            'preset = "anthropic"\ncredential = "api-key"\n')
        d = self.base / "credentials" / "claude"
        d.mkdir(parents=True)
        (d / "secret").write_text("sk-test\n")
        (d / "secret").chmod(0o644)
        row = cs.provider_rows(self.base)[0]
        self.assertEqual((row.state, row.next), ("broken", "nsight configure claude"))
        self.assertIn("readable", row.summary)


class Result:
    def __init__(self, code=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = code, out, err


class HostRows(Tmp):
    def rows(self, which=lambda n: "/usr/bin/podman", run=None, home=None, platform="darwin"):
        return {r.name: r for r in cs.host_rows(home or self.base, which=which, runner=run or (
            lambda cmd, **kw: Result(0, "podman version 5.1\n")), platform=platform)}

    def test_no_podman(self):
        r = self.rows(which=lambda n: None)["podman"]
        self.assertEqual((r.state, r.next), ("broken", "make deps"))
        self.assertEqual(self.rows(which=lambda n: None)["images"].state, "broken")

    def test_an_old_podman_is_broken_in_one_line_and_no_pod_is_tried(self):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return Result(0, "podman version 3.4.4\n")
        rows = self.rows(run=run, platform="linux")
        self.assertEqual(rows["podman"].state, "broken")
        self.assertIn("podman 3.4.4 is older than the 4.9", rows["podman"].summary)
        self.assertEqual(rows["session pod"].state, "broken")
        self.assertIn("podman is too old", rows["session pod"].summary)
        self.assertFalse([c for c in calls if "pod" in c])

    def test_podman_not_running(self):
        def run(cmd, **kw):
            return Result(0, "podman version 5.1\n") if "--version" in cmd else Result(125)
        r = self.rows(run=run)["podman"]
        self.assertEqual((r.state, r.next), ("broken", "podman machine start"))
        self.assertIn("not running", r.summary)

    def test_podman_not_running_on_linux_has_no_machine_to_start(self):
        def run(cmd, **kw):
            return Result(0, "podman version 5.1\n") if "--version" in cmd else Result(125)
        r = self.rows(run=run, platform="linux")["podman"]
        self.assertEqual((r.state, r.next), ("broken", ""))

    def test_images_are_not_called_missing_while_podman_is_not_running(self):
        def run(cmd, **kw):
            return Result(0, "podman version 5.1\n") if "--version" in cmd else Result(125)
        r = self.rows(run=run)["images"]
        self.assertEqual((r.state, r.summary, r.next),
                         ("broken", "podman is not running", "podman machine start"))

    def test_a_missing_image_is_named(self):
        def run(cmd, **kw):
            if cmd[1:3] == ["image", "exists"]:
                return Result(1 if cmd[3] == "nsight-proxy" else 0)
            return Result(0, "podman version 5.1\n")
        r = self.rows(run=run)["images"]
        self.assertEqual((r.state, r.next), ("broken", "make build"))
        self.assertIn("nsight-proxy", r.summary)
        self.assertNotIn("nsight-agent-base", r.summary)

    def test_everything_present(self):
        (self.base / "tools").mkdir()
        (self.base / "tools" / "current.json").write_text('{"key": "abc"}')
        rows = self.rows()
        self.assertEqual({n: r.state for n, r in rows.items()},
                         {"podman": "ok", "session pod": "ok", "images": "ok",
                          "tools bundle": "ok"})

    def test_a_pod_podman_cannot_start_shows_podmans_reason_and_make_deps(self):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd[1:3])
            if cmd[1:3] == ["pod", "start"]:
                return Result(126, err="Error: could not find slirp4netns, the network namespace "
                                       "can't be configured\n")
            return Result(0, "podman version 4.9.3\n")
        r = self.rows(run=run, platform="linux")["session pod"]
        self.assertEqual((r.state, r.next), ("broken", "make deps"))
        self.assertIn("could not find slirp4netns", r.summary)
        self.assertIn(["pod", "rm"], calls[calls.index(["pod", "start"]):])  # removed after

    def test_an_agent_container_podman_cannot_init_breaks_the_session_pod(self):
        def run(cmd, **kw):
            if cmd[1] == "run":
                return Result(125, err="Error: container-init binary not found on the host: "
                                       "stat /usr/libexec/podman/catatonit: no such file\n")
            return Result(0, "podman version 4.9.3\n")
        r = self.rows(run=run, platform="linux")["session pod"]
        self.assertEqual((r.state, r.next), ("broken", "make deps"))
        self.assertIn("container-init binary not found", r.summary)

    def test_the_probe_container_is_started_as_the_agents_is_in_the_probe_pod(self):
        runs, pods = [], []

        def run(cmd, **kw):
            if cmd[1:3] == ["pod", "create"]:
                pods.append(cmd[cmd.index("--name") + 1])
            if cmd[1] == "run":
                runs.append(cmd)
            return Result(0, "podman version 5.1\n")
        self.rows(run=run)
        flags = subprocess.run([str(REPO / "libexec" / "nsight-agent-flags"), "container"],
                               capture_output=True, text=True).stdout.split()
        call, = runs
        self.assertEqual(call[call.index("--pod") + 1], pods[0])
        self.assertIn("--init", call)
        self.assertEqual(call[-1], "nsight-agent-base")
        for flag in flags:
            self.assertIn(flag, call)

    def test_no_probe_container_without_the_agent_image(self):
        def run(cmd, **kw):
            self.assertNotEqual(cmd[1], "run")
            if cmd[1:3] == ["image", "exists"]:
                return Result(1)
            return Result(0, "podman version 5.1\n")
        rows = self.rows(run=run)
        self.assertEqual(rows["session pod"].state, "ok")
        self.assertEqual(rows["images"].state, "broken")

    def test_the_probe_pod_is_made_as_a_sessions_pod_is(self):
        created = []

        def run(cmd, **kw):
            if cmd[1:3] == ["pod", "create"]:
                created.append(cmd)
            return Result(0, "podman version 5.1\n")
        self.rows(run=run)
        flags = subprocess.run([str(REPO / "libexec" / "nsight-agent-flags"), "pod"],
                               capture_output=True, text=True).stdout.split()
        self.assertEqual(created[0][-len(flags):], flags)

    def test_the_pod_is_not_probed_while_podman_is_not_running(self):
        def run(cmd, **kw):
            self.assertNotEqual(cmd[1:2], ["pod"])
            return Result(0, "podman version 5.1\n") if "--version" in cmd else Result(125)
        r = self.rows(run=run)["session pod"]
        self.assertEqual((r.state, r.next), ("broken", "podman machine start"))

    def test_no_tools_bundle_is_unset(self):
        r = self.rows()["tools bundle"]
        self.assertEqual((r.state, r.next), ("unset", "make build"))


class IntegrationRows(Tmp):
    def add(self, name, toml, **files):
        d = self.base / "integrations" / name
        d.mkdir(parents=True)
        (d / "integration.toml").write_text('name = "%s"\ndescription = "d"\n%s' % (name, toml))
        for rel, body in files.items():
            script(d / rel.replace("__", "/"), body)

    def found(self):
        return nsight_integrations.discover([self.base / "integrations"])

    def test_a_substrate_with_a_status_is_in_gpu_substrates(self):
        self.add("gpus", '[status]\nrun = "host/status"\n[broker]\n'
                 'state = "g/s"\n[substrate]\nkind = "gpus"\n',
                 host__status=say(state="ok", summary="2 GPUs"))
        row, = cs.integration_rows(self.found(), self.base)
        self.assertEqual((row.group, row.name, row.state, row.summary),
                         ("GPU substrates", "gpus", "ok", "2 GPUs"))

    def test_the_configure_command_names_the_row_and_is_its_change_command(self):
        self.add("svc", '[configure]\ncommand = "svcmd"\nhandler = "host/configure"\n'
                 '[status]\nrun = "host/status"\n',
                 host__configure="exit 0\n", host__status=say(state="unset", summary="x", next="nsight configure svcmd"))
        row, = cs.integration_rows(self.found(), self.base)
        self.assertEqual((row.group, row.name, row.change), ("Services", "svcmd", "nsight configure svcmd"))

    def test_without_a_status_the_marker_file_decides(self):
        self.add("svc", '[configure]\ncommand = "svc"\nhandler = "host/configure"\n'
                 'configured = "credentials/svc/svc.json"\n', host__configure="exit 0\n")
        row, = cs.integration_rows(self.found(), self.base)
        self.assertEqual((row.state, row.next), ("unset", "nsight configure svc"))
        (self.base / "credentials" / "svc").mkdir(parents=True)
        (self.base / "credentials" / "svc" / "svc.json").write_text("{}")
        row, = cs.integration_rows(self.found(), self.base)
        self.assertEqual((row.state, row.summary), ("ok", "saved"))

    def test_a_broken_descriptor_is_not_a_row(self):
        self.add("bad", '[status]\nrun = "host/missing"\n')
        self.assertEqual(cs.integration_rows(self.found(), self.base), [])


def R(group, name, state, summary="", next="", change=""):
    return cs.Row(group, name, state, summary, next, change)


FULL = [R("Host", "podman", "ok", "podman version 5.1"),
        R("Model providers", "claude", "ok", "anthropic / api-key", change="nsight configure claude"),
        R("Model providers", "codex", "unset", next="nsight configure codex"),
        R("GPU substrates", "local", "unavailable", "needs Linux"),
        R("GPU substrates", "remote", "ok", "key saved"),
        R("GPU substrates", "batch", "broken", "gateway not answering", "nsight configure batch"),
        R("Services", "notify", "unset", "no mail server", next="nsight configure notify")]


class Readiness(unittest.TestCase):
    def test_ready_lists_the_ok_providers_and_substrates(self):
        ready, text = cs.readiness(FULL)
        self.assertTrue(ready)
        self.assertEqual(text, "Ready: claude sessions on remote.")

    def test_no_provider(self):
        rows = [r for r in FULL if r.name != "claude"]
        ready, text = cs.readiness(rows)
        self.assertFalse(ready)
        self.assertEqual(text, "Not ready: no model provider. Next: nsight configure codex")

    def test_no_substrate_names_the_first_fix(self):
        rows = [r for r in FULL if r.name != "remote"]
        ready, text = cs.readiness(rows)
        self.assertFalse(ready)
        self.assertEqual(text, "Not ready: no GPU substrate. Next: nsight configure batch")

    def test_an_unavailable_substrate_alone_has_no_next(self):
        rows = [r for r in FULL if r.group != "GPU substrates" or r.name == "local"]
        ready, text = cs.readiness(rows)
        self.assertEqual((ready, text), (False, "Not ready: no GPU substrate."))

    def test_a_broken_host_row_comes_first(self):
        rows = [R("Host", "podman", "broken", "not running", next="podman machine start")] + FULL[1:]
        ready, text = cs.readiness(rows)
        self.assertEqual((ready, text), (False, "Not ready: podman is not ok. Next: podman machine start"))


class Render(unittest.TestCase):
    def test_every_state_is_a_word_headings_say_where_a_group_stands_and_unset_rows_say_what_to_run(self):
        text = cs.render(FULL, "Ready: claude sessions on remote.")
        self.assertEqual(text, """\
Host: ready
  podman  ok           podman version 5.1

Model providers: claude
  claude  ok           anthropic / api-key
  codex   not set      nsight configure codex

GPU substrates: remote
  local   unavailable  needs Linux
  remote  ok           key saved
  batch   broken       gateway not answering -- fix: nsight configure batch

Services: optional, none configured
  notify  not set      nsight configure notify

Ready: claude sessions on remote.

Change a setting: nsight configure <name>.
""")

    def test_there_is_no_escape_sequence_and_empty_groups_are_omitted(self):
        text = cs.render([FULL[0]], "x")
        self.assertNotIn("\x1b", text)
        self.assertNotIn("Services", text)

    def test_json_has_the_rows_and_the_verdict(self):
        data = json.loads(cs.to_json(FULL, True, "Ready: claude sessions on remote."))
        self.assertEqual((data["ready"], data["text"]), (True, "Ready: claude sessions on remote."))
        self.assertEqual(sorted(data["rows"][0]),
                         ["change", "group", "name", "next", "state", "summary"])


class Collect(Tmp):
    def test_groups_come_in_order_and_names_are_sorted(self):
        found = nsight_integrations.Found()
        rows = cs.collect(found, self.base, which=lambda n: None)
        groups = [r.group for r in rows]
        self.assertEqual(groups, sorted(groups, key=cs.GROUPS.index))


if __name__ == "__main__":
    unittest.main()
