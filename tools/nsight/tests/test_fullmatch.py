#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Validation patterns match the whole value: `^...$` with re.match lets a trailing newline
through ("j0001\\n", "/x/repo\\n"), and a shell's $(...) then strips it, so what runs is not
what was checked.
"""
import re
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "libexec"))
import nsight_hostrec  # noqa: E402
import nsight_jobs  # noqa: E402
from nsightbrokers import request, validate as lb  # noqa: E402


class FullMatch(unittest.TestCase):
    def test_no_trailing_newline_passes(self):
        for pattern in (lb.SESSION_RE, lb.JOB_ID_RE, lb.REFERENCE_RE, lb.TOOLS_KEY_RE,
                        lb.GPU_RE, lb.MEMORY_RE, request.OUT_RE):
            good = {"MEMORY_RE": "8g", "JOB_ID_RE": "j0001"}.get(
                next(k for k, v in vars(lb).items() if v is pattern) if pattern is not
                request.OUT_RE else "", "abc")
            with self.subTest(pattern=pattern.pattern):
                self.assertTrue(pattern.fullmatch(good))
        self.assertFalse(nsight_hostrec.valid_base("main\n"))
        digest = "img@sha256:" + "a" * 64
        self.assertTrue(lb.DIGEST_RE.search(digest))
        self.assertFalse(lb.DIGEST_RE.search(digest + "\n"))
        self.assertFalse(nsight_hostrec.is_text("x\n"))

    def test_the_code_uses_fullmatch_on_these_patterns(self):
        # source text: no `.match(` / `.search(` on an anchored validation pattern in host
        # code, whichever module defines the pattern (the names are collected from every
        # scanned file first, so a pattern moved into another module stays watched)
        # libexec/nsightbrokers/** and each integration's host code (its scripts and modules, a
        # gateway that runs on a cluster included) are host code too (same scan)
        sources = {}
        paths = [*(REPO / "libexec").iterdir(), *(REPO / "libexec" / "nsightbrokers").rglob("*.py"),
                 *(p for p in (REPO / "integrations").glob("*/host/**/*")
                   if p.suffix in ("", ".py") and "__pycache__" not in p.parts)]
        for path in sorted(paths):
            if path.is_file():
                text = path.read_text(errors="replace")
                if path.suffix == ".py" or text.startswith("#!/usr/bin/env python3"):
                    sources[str(path.relative_to(REPO))] = text
        bad = unanchored_matches(sources)
        self.assertEqual(bad, [], "\n".join(bad))


# `NAME = re.compile(r"...$")`, anchored at the start or not, with or without flags after the
# pattern: `$` matches before a trailing newline, under .match and .search alike
ANCHORED = re.compile(r"""^(\w+) = re\.compile\(\s*r(["'])[^\n]*\$\2\s*(?:,[^)]*)?\)""", re.M)


def unanchored_matches(sources):
    """`sources` is {file name: text}. The lines that apply .match or .search to an anchored
    pattern (any pattern any file defines, called bare or as module.NAME) or re.match on a literal
    anchored pattern (re.match(r"^...$")): each lets a trailing newline through."""
    names = {m.group(1) for text in sources.values() for m in ANCHORED.finditer(text)}
    bad = []
    for fname, text in sources.items():
        for n, line in enumerate(text.splitlines(), 1):
            for name in names:
                if re.search(r"(?<![\w])(?:\w+\.)*%s\.(?:match|search)\(" % re.escape(name),
                             line):
                    bad.append("%s:%d: %s" % (fname, n, line.strip()))
            if re.search(r"re\.match\(r[\"']\^.*\$[\"']", line):
                bad.append("%s:%d: %s" % (fname, n, line.strip()))
    return bad


class DetectionBites(unittest.TestCase):
    """The scan above would be blind to these if it only looked in the defining file."""

    DEFINE = 'GPU_RE = re.compile(r"^[a-z0-9]+$")\n'

    def flags(self, **sources):
        return unanchored_matches(sources)

    def test_a_name_defined_in_another_module(self):
        self.assertTrue(self.flags(validate=self.DEFINE, local="ok = GPU_RE.match(g)\n"))

    def test_a_module_qualified_name(self):
        self.assertTrue(self.flags(validate=self.DEFINE, local="ok = validate.GPU_RE.match(g)\n"))
        self.assertTrue(self.flags(validate=self.DEFINE,
                                   local="ok = nsight_jobs.x.GPU_RE.search(g)\n"))

    def test_search(self):
        self.assertTrue(self.flags(a=self.DEFINE + "ok = GPU_RE.search(g)\n"))

    def test_a_suffix_pattern_without_a_start_anchor(self):
        self.assertTrue(self.flags(a='D_RE = re.compile(r"@sha256:[0-9a-f]{64}$")\n'
                                     'ok = D_RE.search(ref)\n'))

    def test_a_pattern_with_flags(self):
        for text in ('X_RE = re.compile(r"^a$", re.A)\nok = X_RE.match(v)\n',
                     'X_RE = re.compile(r"^a$",\n re.I)\nok = X_RE.match(v)\n',
                     "X_RE = re.compile(r'^a$', flags=re.A)\nok = X_RE.match(v)\n"):
            with self.subTest(text=text):
                self.assertTrue(self.flags(a=text))

    def test_a_literal_pattern(self):
        self.assertTrue(self.flags(a='ok = re.match(r"^j\\d+$", v)\n'))
        # re.search with ^...$ is a scan of lines (nsight-tools), not a validation: not flagged
        self.assertEqual(self.flags(a='m = re.search(r"^j$", v, re.M)\n'), [])

    def test_the_safe_forms_are_not_flagged(self):
        self.assertEqual(self.flags(validate=self.DEFINE, local=(
            "ok = GPU_RE.fullmatch(g)\nok = validate.GPU_RE.fullmatch(g)\n"
            "ok = OTHER_GPU_RE.match(g)\nx = re.match(r'^a', v)\n")), [])


if __name__ == "__main__":
    unittest.main()
