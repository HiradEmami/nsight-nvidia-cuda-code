#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The agent holds no Modal credential, package or route: Modal is reached through the session's
host broker (nsight-run), which holds the token. These read the sources that build the agent image
and what it is told, so a line that brings Modal into the agent fails here.
"""
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
AGENT_FILES = [p for p in (REPO / "agent").rglob("*")
               if p.is_file() and "__pycache__" not in p.parts]
TEXT = {p: p.read_text(errors="replace") for p in AGENT_FILES}


class AgentHasNoModal(unittest.TestCase):
    def test_the_agent_image_installs_no_modal_package_or_cli(self):
        dockerfile = (REPO / "harness/images/agent/Dockerfile").read_text()
        self.assertNotRegex(dockerfile, r"\bmodal\b[^\n]*(install|setup)|(install|pip)[^\n]*\bmodal\b")

    def test_the_entrypoint_exports_no_modal_credential(self):
        entry = (REPO / "harness/images/agent/entrypoint.sh").read_text()
        for name in ("MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET", "MODAL_CONFIG_PATH"):
            self.assertNotIn(name, entry)

    def test_no_agent_mount_reaches_the_modal_credential(self):
        self.assertNotIn("credentials/modal", (REPO / "bin/nsight").read_text())

    def test_nothing_the_agent_is_told_has_it_run_modal_or_use_its_token(self):
        for path, text in TEXT.items():
            for pattern in (r"\bmodal (token|setup|run|deploy|shell)\b", r"MODAL_TOKEN",
                            r"~/\.modal\.toml", r"`modal` (CLI|command|binary)"):
                self.assertIsNone(re.search(pattern, text),
                                  "%s: %s" % (path.relative_to(REPO), pattern))

    def test_the_integration_has_nothing_in_the_agent_image(self):
        # a substrate is its hint and nsight-run: no agent/ directory is baked for it
        self.assertFalse((REPO / "integrations" / "modal" / "agent").exists())


if __name__ == "__main__":
    unittest.main()
