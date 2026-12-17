#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The agent reaches operator email only through `nsight-notify-send`: its prompts say so, name no mail
client, and the pod's egress rules open no mail port.
"""
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


class AgentPrompts(unittest.TestCase):
    def test_the_prompts_that_send_mail_use_the_broker_client(self):
        for name in ("nsight-notify.md", "nsight-review.md"):
            text = (REPO / "agent" / "subagents" / name).read_text()
            with self.subTest(prompt=name):
                self.assertIn("nsight-notify-send", text)
                self.assertIn("nsight configure notify", text)
                for forbidden in ("smtplib", "postfix",
                                  "nsight-notify@localhost", "sendmail"):
                    self.assertNotIn(forbidden, text)

    def test_no_agent_file_opens_an_smtp_connection(self):
        for path in (REPO / "agent").rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts:
                text = path.read_text(errors="replace")
                self.assertNotRegex(text, r"smtplib\.SMTP", str(path))


class Egress(unittest.TestCase):
    def test_the_proxy_opens_no_mail_port_to_the_host(self):
        text = (REPO / "harness" / "images" / "proxy" / "entrypoint.sh").read_text()
        self.assertNotRegex(text, r"--dport\s+25\b")


if __name__ == "__main__":
    unittest.main()
