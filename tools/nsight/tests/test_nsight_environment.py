#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for libexec/nsight_environment.py: the reference check and the session's host record."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "libexec"))
import nsight_environment as env  # noqa: E402


class Parse(unittest.TestCase):
    def test_a_reference_names_its_registry(self):
        for ref in ("nvcr.io/nvidia/cuda:13.2.1-devel-ubuntu24.04", "docker.io/library/ubuntu",
                    "registry.example:5000/a/b@sha256:" + "a" * 64):
            with self.subTest(ref):
                env.parse(ref)
        for ref in ("ubuntu:24.04", "my-env:1", "localhost/x:1", "localhost:5000/x", "",
                    "nvcr.io/UPPER/x", None):
            with self.subTest(ref):
                with self.assertRaisesRegex(env.Refused, "not a registry image reference"):
                    env.parse(ref)

    def test_check_command(self):
        cmd = [sys.executable, str(REPO / "libexec" / "nsight_environment.py"), "check"]
        self.assertEqual(subprocess.run(cmd + ["nvcr.io/nvidia/cuda:13"]).returncode, 0)
        proc = subprocess.run(cmd + ["my-env:1"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("build and push your own image first", proc.stderr)


def podman_said(rc=0, err="", raises=None):
    """A stand-in for subprocess.run that answers like `podman manifest inspect`."""
    def run(cmd, **kw):
        run.cmd = cmd
        if raises:
            raise raises
        return SimpleNamespace(returncode=rc, stdout="{}" if rc == 0 else "", stderr=err)
    return run


# What podman said for each case, as observed against real registries.
UNKNOWN = ('Error: getting content of manifest list or image nvcr.io/nvidia/cuda:no-such-tag: reading image '
           '"docker://nvcr.io/nvidia/cuda:no-such-tag": reading manifest no-such-tag in nvcr.io/nvidia/cuda: '
           'manifest unknown')
DENIED = ('Error: getting content of manifest list or image nvcr.io/nvidia/does-not-exist:1: reading image '
          '"docker://nvcr.io/nvidia/does-not-exist:1": reading manifest 1 in nvcr.io/nvidia/does-not-exist: '
          'requested access to the resource is denied')
NO_HOST = ('Error: getting content of manifest list or image registry.invalid/foo/bar:1: reading image '
           '"docker://registry.invalid/foo/bar:1": pinging container registry registry.invalid: Get '
           '"https://registry.invalid/v2/": dial tcp: lookup registry.invalid: no such host')


class Resolve(unittest.TestCase):
    REF = "nvcr.io/nvidia/cuda:no-such-tag"

    def test_the_manifest_is_read_without_pulling(self):
        run = podman_said()
        self.assertEqual(env.resolve(self.REF, run=run), ("ok", ""))
        self.assertEqual(run.cmd, ["podman", "manifest", "inspect", self.REF])

    def test_the_registrys_answer_is_told_apart(self):
        for err, want in ((UNKNOWN, "missing"), ("manifest unknown: manifest unknown", "missing"),
                          ("name unknown: repository name not known to registry", "missing"),
                          (DENIED, "denied"), ("unauthorized: authentication required", "denied"),
                          (NO_HOST, "unchecked"), ("some new podman message", "unchecked"), ("", "unchecked")):
            with self.subTest(err[:50]):
                got, said = env.resolve(self.REF, run=podman_said(125, err))
                self.assertEqual(got, want)
                self.assertTrue(said)

    def test_a_podman_that_cannot_answer_leaves_the_image_unchecked(self):
        for raises in (FileNotFoundError("podman"), subprocess.TimeoutExpired("podman", 30), OSError("boom")):
            with self.subTest(type(raises).__name__):
                got, said = env.resolve(self.REF, run=podman_said(raises=raises))
                self.assertEqual(got, "unchecked")
                self.assertTrue(said)


def fake_podman(bin_dir, rc, err):
    path = Path(bin_dir) / "podman"
    path.write_text('#!/bin/sh\nprintf "%%s\\n" "$*" >> "%s/calls"\n[ "$1 $2" = "manifest inspect" ] || exit 0\n'
                    'printf "%%s\\n" "%s" >&2\nexit %d\n' % (bin_dir, err.replace('"', '\\"'), rc))
    path.chmod(0o755)


class ResolveCommand(unittest.TestCase):
    REF = "nvcr.io/nvidia/cuda:no-such-tag"

    def resolve(self, rc, err):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        fake_podman(d.name, rc, err)
        cmd = [sys.executable, str(REPO / "libexec" / "nsight_environment.py"), "resolve", self.REF]
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              env={**os.environ, "PATH": d.name + os.pathsep + os.environ["PATH"]})
        return proc

    def test_an_image_that_resolves_is_accepted_quietly(self):
        proc = self.resolve(0, "")
        self.assertEqual((proc.returncode, proc.stderr), (0, ""))

    def test_a_missing_tag_is_refused_and_named(self):
        proc = self.resolve(125, UNKNOWN)
        self.assertEqual(proc.returncode, 1)
        self.assertIn(self.REF, proc.stderr)
        self.assertIn("does not exist", proc.stderr)
        self.assertNotIn("--no-image-check", proc.stderr)  # skipping the check would not make it exist

    def test_a_denied_image_is_refused_with_the_fix_and_the_way_past(self):
        proc = self.resolve(125, DENIED)
        self.assertEqual(proc.returncode, 1)
        self.assertIn(self.REF, proc.stderr)
        self.assertIn("podman login nvcr.io", proc.stderr)
        self.assertIn("--no-image-check", proc.stderr)

    def test_an_unreachable_registry_only_warns(self):
        proc = self.resolve(125, NO_HOST)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("warning", proc.stderr)
        self.assertIn("pulled when the first job runs", proc.stderr)


class Record(unittest.TestCase):
    def test_the_record_holds_the_reference_and_the_current_tools(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            (home / "tools").mkdir()
            (home / "tools" / "current.json").write_text(json.dumps({"key": "nsys-1-ncu-1"}))
            env.write_record(home, "s1", "nvcr.io/nvidia/cuda:13")
            path = home / "sessions" / "s1" / "environment.json"
            self.assertEqual(json.loads(path.read_text()),
                             {"reference": "nvcr.io/nvidia/cuda:13", "tools": "nsys-1-ncu-1"})
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(env.Refused):
                env.write_record(home, "s1", "my-env:1")
            self.assertEqual(json.loads(path.read_text())["reference"], "nvcr.io/nvidia/cuda:13")

    def test_a_new_environment_rewrites_the_same_file(self):
        # The agent's read-only bind mount follows the file, so a rename would hide the change.
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            env.write_record(home, "s1", "nvcr.io/nvidia/cuda:13")
            path = home / "sessions" / "s1" / "environment.json"
            inode = path.stat().st_ino
            env.write_record(home, "s1", "nvcr.io/nvidia/cuda:14")
            self.assertEqual(path.stat().st_ino, inode)
            self.assertEqual(json.loads(path.read_text())["reference"], "nvcr.io/nvidia/cuda:14")

    def test_a_reader_sees_a_whole_record_at_every_write(self):
        # A hook or nsight-run reads the mount while the operator sets a new environment.
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            env.write_record(home, "s1", "nvcr.io/nvidia/cuda:13.2.1-devel-ubuntu24.04")
            path = home / "sessions" / "s1" / "environment.json"
            seen, real = [], {"open": os.open, "write": os.write, "ftruncate": os.ftruncate}

            def spy(name):
                def call(*a):
                    out = real[name](*a)
                    seen.append(json.loads(path.read_text())["reference"])
                    return out
                return call
            with mock.patch("os.open", spy("open")), mock.patch("os.write", spy("write")), \
                    mock.patch("os.ftruncate", spy("ftruncate")):
                env.write_record(home, "s1", "nvcr.io/nvidia/cuda:14")
            self.assertEqual(seen, ["nvcr.io/nvidia/cuda:13.2.1-devel-ubuntu24.04",
                                    "nvcr.io/nvidia/cuda:14", "nvcr.io/nvidia/cuda:14"])
            self.assertEqual(path.read_text(), json.dumps(
                {"reference": "nvcr.io/nvidia/cuda:14"}, indent=2, sort_keys=True) + "\n")

    def test_stale_says_how_to_move_to_the_current_tools(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            (home / "tools").mkdir()
            (home / "tools" / "current.json").write_text(json.dumps({"key": "t1"}))
            env.write_record(home, "s1", "nvcr.io/nvidia/cuda:13")
            cmd = [sys.executable, str(REPO / "libexec" / "nsight_environment.py"), "stale", "s1"]
            run = lambda: subprocess.run(cmd, capture_output=True, text=True,  # noqa: E731
                                         env={"NSIGHT_HOME": d, "PATH": "/usr/bin:/bin"})
            self.assertEqual((run().returncode, run().stderr), (0, ""))
            (home / "tools" / "current.json").write_text(json.dumps({"key": "t2"}))
            proc = run()
            self.assertEqual(proc.returncode, 0)
            self.assertIn("s1's jobs get the tools bundle t1; the current one is t2", proc.stderr)
            self.assertIn("set environment nvcr.io/nvidia/cuda:13", proc.stderr)

    def test_current_tools_is_a_valid_key_or_none(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            self.assertIsNone(env.current_tools(home))
            (home / "tools").mkdir()
            for body, key in (('{"key": "t1"}', "t1"), ('{"key": "../x"}', None),
                              ('[]', None), ('{', None)):
                (home / "tools" / "current.json").write_text(body)
                self.assertEqual(env.current_tools(home), key, body)


if __name__ == "__main__":
    unittest.main()
