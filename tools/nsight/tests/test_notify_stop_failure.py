#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for agent/hooks/notify-stop-failure: the StopFailure hook that emails the operator,
with no model in the way, when the orchestrator's turn ends on an API error.

The hook runs as Claude Code runs it: the event as JSON on stdin, inside the session's git clone.
`nsight-notify-send` is a fake first on PATH that records what it was given.
"""
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK = REPO_ROOT / "agent" / "hooks" / "notify-stop-failure"

FAKE_SEND = """#!/bin/sh
# records argv (one per line) and stdin; SEND_RESULT is what it prints
printf '%s\\n' "$@" > "$FAKE_DIR/argv"
cat > "$FAKE_DIR/stdin"
n=$(cat "$FAKE_DIR/calls" 2>/dev/null || echo 0)
echo $((n + 1)) > "$FAKE_DIR/calls"
echo "${SEND_RESULT:-SENT}"
[ "${SEND_RESULT:-SENT}" = SENT ]
"""


class Hook(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.clone = tmp / "bright-copper-falcon"
        (self.clone / ".nsight").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.clone)], check=True)
        self.fake = tmp / "fake"
        self.fake.mkdir()
        send = self.fake / "nsight-notify-send"
        send.write_text(FAKE_SEND)
        send.chmod(send.stat().st_mode | stat.S_IXUSR)
        self.env = {**os.environ, "PATH": f"{self.fake}:{os.environ['PATH']}",
                    "FAKE_DIR": str(self.fake)}

    def tearDown(self):
        self._tmp.cleanup()

    def fire(self, error="rate_limit", details="You've hit your limit · resets 3pm", env=None,
             payload=None):
        event = payload if payload is not None else {
            "hook_event_name": "StopFailure", "error": error, "error_details": details,
            "last_assistant_message": "secret source: int main() {}"}
        return subprocess.run([sys.executable, str(HOOK)], input=json.dumps(event), text=True,
                              capture_output=True, cwd=self.clone, env=env or self.env, timeout=60)

    def sent(self):
        p = self.fake / "calls"
        return int(p.read_text()) if p.exists() else 0

    def argv(self):
        return (self.fake / "argv").read_text().splitlines()

    def body(self):
        return (self.fake / "stdin").read_text()

    def test_sends_one_plain_text_email_with_the_facts(self):
        r = self.fire()
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        self.assertEqual(self.sent(), 1)
        argv = self.argv()
        self.assertIn("--text", argv)
        subject = argv[argv.index("--subject") + 1]
        self.assertIn("bright-copper-falcon", subject)
        self.assertIn("rate_limit", subject)
        body = self.body()
        self.assertIn("bright-copper-falcon", body)
        self.assertIn("rate_limit", body)
        self.assertIn("resets 3pm", body)
        self.assertRegex(body, r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")

    def test_the_email_says_how_to_reconnect_and_resume(self):
        self.fire()
        body = self.body()
        self.assertIn("nsight session resume bright-copper-falcon", body)
        self.assertIn("--headless", body)
        self.assertIn("Continue", body)

    def test_the_email_carries_nothing_the_agent_said(self):
        self.fire()
        self.assertNotIn("secret source", self.body())
        self.assertNotIn("int main", " ".join(self.argv()))

    def test_provider_text_is_capped_and_cleaned(self):
        self.fire(details="x" * 5000 + "\x1b[31mred\x07")
        body = self.body()
        self.assertLess(len(body), 2500)
        self.assertNotIn("\x1b", body)
        self.assertNotIn("\x07", body)

    def test_an_unexpected_error_type_is_unknown_not_quoted(self):
        self.fire(error="rate_limit\nBcc: x@example.com")
        self.assertNotIn("Bcc", " ".join(self.argv()))
        self.assertIn("unknown", self.argv()[self.argv().index("--subject") + 1])

    def test_a_missing_details_field_still_sends(self):
        r = self.fire(payload={"hook_event_name": "StopFailure", "error": "billing_error"})
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.sent(), 1)
        self.assertIn("billing_error", self.body())

    def test_a_second_failure_of_the_same_kind_inside_the_interval_sends_nothing(self):
        self.fire()
        self.fire()
        self.fire()
        self.assertEqual(self.sent(), 1)

    def test_the_next_email_counts_the_failures_it_did_not_send(self):
        self.fire()
        self.fire()
        self.fire()
        state = self.clone / ".nsight" / "stop-failure.json"
        data = json.loads(state.read_text())
        data["rate_limit"]["last_sent"] -= 3600  # an hour ago
        state.write_text(json.dumps(data))
        self.fire()
        self.assertEqual(self.sent(), 2)
        self.assertRegex(self.body(), r"2 more[^\n]*since")

    def test_a_different_error_type_sends(self):
        self.fire("rate_limit")
        self.fire("authentication_failed")
        self.assertEqual(self.sent(), 2)

    def test_a_send_that_failed_does_not_start_the_interval(self):
        self.fire(env={**self.env, "SEND_RESULT": "NOT SENT: operator email is not set up"})
        self.fire()
        self.assertEqual(self.sent(), 2)

    def test_no_notify_tool_is_silent_and_succeeds(self):
        (self.fake / "nsight-notify-send").unlink()
        r = self.fire(env={**self.env, "PATH": "/usr/bin:/bin"})
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_garbage_stdin_and_a_corrupt_state_file_fail_open(self):
        r = subprocess.run([sys.executable, str(HOOK)], input="not json", text=True,
                           capture_output=True, cwd=self.clone, env=self.env, timeout=60)
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        (self.clone / ".nsight" / "stop-failure.json").write_text("{broken")
        r = self.fire()
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.assertEqual(self.sent(), 1)

    def test_a_session_name_that_is_not_a_name_is_not_put_in_the_email(self):
        odd = self.clone.parent / "bad name;rm -rf"
        self.clone.rename(odd)
        self.clone = odd
        self.fire()
        self.assertNotIn("rm -rf", self.body() + " ".join(self.argv()))


class Registration(unittest.TestCase):
    def test_settings_registers_it_for_every_stop_failure(self):
        hooks = json.loads((REPO_ROOT / "agent" / "settings.json").read_text())["hooks"]
        found = [h["command"] for g in hooks["StopFailure"] for h in g["hooks"]]
        self.assertEqual(found, ["/usr/local/libexec/nsight/hooks/notify-stop-failure"])
        self.assertTrue(all("matcher" not in g for g in hooks["StopFailure"]))

    def test_the_hook_is_executable(self):
        self.assertTrue(HOOK.stat().st_mode & stat.S_IXUSR)


if __name__ == "__main__":
    unittest.main()
