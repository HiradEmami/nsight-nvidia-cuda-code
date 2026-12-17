# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The operator email template (agent/subagents/nsight-notify.md): a cycle email reports the
cycle, the final email carries the review and the end-to-end result, and no email copies
the review's finding tags."""
import re
import unittest
from pathlib import Path

NOTIFY = Path(__file__).resolve().parent.parent / "agent" / "subagents" / "nsight-notify.md"


class TestNotifyTemplate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        text = NOTIFY.read_text()
        cls.template = text[text.index("MIME-Version:"):text.index("## Send")]

    def _section(self, start, end):
        return self.template[self.template.index(start):self.template.index(end)]

    def test_domain_and_intent_share_one_row(self):
        self.assertIn(">Domain / Intent</td>", self.template)
        self.assertNotRegex(self.template, r">(Domain|Intent)</td>")

    def test_cycle_row_present(self):
        self.assertIn(">Cycle</td>", self.template)

    def test_review_is_final_email_only(self):
        final = self._section("FINAL EMAIL ONLY", "END FINAL EMAIL ONLY")
        self.assertIn("REVIEW", final)
        self.assertIn("RESULT", final)
        cycle = self._section("CYCLE EMAIL ONLY", "END CYCLE EMAIL ONLY")
        self.assertNotIn("REVIEW", cycle)

    def test_no_finding_tags_rendered(self):
        # Tags may be named in instructions (comments), never as rendered text.
        rendered = re.sub(r"<!--.*?-->", "", self.template, flags=re.S)
        for tag in ("[change]", "[attention]", "[info]"):
            self.assertNotIn(tag, rendered)

    def test_cycles_since_last_email_tracked(self):
        text = NOTIFY.read_text()
        self.assertIn("cat .nsight/notify-cycle", text)
        self.assertIn("> .nsight/notify-cycle", text)

    def test_speed_is_a_ratio_never_a_percentage(self):
        text = NOTIFY.read_text()
        self.assertIn("**Speed as a ratio.**", text)
        self.assertIn("1.23x faster", text)
        self.assertNotRegex(text, r"\d+% (speedup|faster)")


if __name__ == "__main__":
    unittest.main()
