#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The images' build context (the repo root) leaves out what .dockerignore names, at any depth:
its patterns are read the way podman reads them, where `*` stays inside one path segment, `**`
spans any number, and a pattern is matched against the whole path from the root, and against
each of the path's parents.
"""
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def pattern_regex(pattern):
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(out)


def patterns():
    lines = (REPO / ".dockerignore").read_text().splitlines()
    return [pattern_regex(l.strip().rstrip("/")) for l in lines if l.strip() and not l.startswith("#")]


def ignored(path):
    parts = path.split("/")
    return any(p.fullmatch("/".join(parts[:n])) for p in patterns() for n in range(1, len(parts) + 1))


class BuildContext(unittest.TestCase):
    def test_caches_checkouts_and_tarballs_are_left_out_at_any_depth(self):
        for path in ("agent/hooks/__pycache__/_nsight_fold.cpython-312.pyc", "libexec/stray.pyc",
                     ".git/HEAD", ".git", ".claude/worktrees/x/agent/CLAUDE.md", "integrations/x/.claude/a",
                     ".venv/bin/python", "integrations/local/.venv/lib/a",
                     "nsight-trace-x-20261113.tar.gz", "demo/run.tar.gz"):
            self.assertTrue(ignored(path), msg=path)

    def test_what_the_images_copy_is_kept(self):
        for path in ("agent/hooks/guard-read-only", "agent/hooks/_nsight_fold.py", "libexec/nsight-run",
                     "integrations/local/integration.toml", "harness/images/proxy/credproxy.py",
                     "agent/subagents/verify.md"):
            self.assertFalse(ignored(path), msg=path)


if __name__ == "__main__":
    unittest.main()
