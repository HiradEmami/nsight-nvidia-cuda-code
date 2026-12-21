#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for libexec/nsight-session-share's credential redaction.

share replaces anything shaped like a known key with <REDACTED:label> and warns. Each test builds a fake NSIGHT_HOME / NSIGHT_SESSIONS pair in a temp dir.
"""
import io
import json
import os
import tarfile
import tempfile
import unittest
from pathlib import Path

from tests.limits import run_limited

REPO_ROOT = Path(__file__).resolve().parent.parent
SHARE = REPO_ROOT / "libexec" / "nsight-session-share"
NSIGHT = REPO_ROOT / "bin" / "nsight"
NAME = "test-session"
SLUG = "-home-nsight-user--nsight-sessions-" + NAME

API_KEY = "sk-" + "a" * 30
BROKER_KEY = "nvapi-" + "b" * 30


class ShareRedactionTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.nsight_home = root / "nsight"
        self.sessions = root / "sessions"
        (self.nsight_home).mkdir()
        state = self.sessions / NAME / ".nsight"
        state.mkdir(parents=True)
        (self.nsight_home / "sessions" / NAME).mkdir(parents=True)
        (self.nsight_home / "sessions" / NAME / "host.json").write_text(json.dumps({"name": NAME}))
        self.project = self.nsight_home / "projects" / SLUG
        self.project.mkdir(parents=True)
        self.integrations = root / "integrations"

    def tearDown(self):
        self._tmp.cleanup()

    def transcript(self, text):
        (self.project / "orch.jsonl").write_text(text)

    def add_integration(self, name, share="records", files=()):
        """An integration with a substrate whose per-session state is $NSIGHT_HOME/<name>/sessions."""
        d = self.integrations / name
        (d / "host").mkdir(parents=True, exist_ok=True)
        (d / "integration.toml").write_text(
            'name = "%s"\ndescription = "a broker"\n[broker]\n'
            'state = "%s/sessions"\nshare = "%s"\nshare_files = [%s]\n'
            % (name, name, share, ", ".join('"%s"' % f for f in files)))

    def add_share_dirs(self, *dirs):
        """An integration that asks `nsight session share` to take these directories of .nsight/."""
        d = self.integrations / "dirs"
        d.mkdir(parents=True, exist_ok=True)
        (d / "integration.toml").write_text(
            'name = "dirs"\ndescription = "asks for directories"\n[host]\nshare_dirs = [%s]\n'
            % ", ".join('"%s"' % x for x in dirs))

    def share(self):
        env = {**os.environ, "NSIGHT_HOME": str(self.nsight_home), "NSIGHT_SESSIONS": str(self.sessions),
               "NSIGHT_INTEGRATIONS": str(self.integrations)}
        # Limited: share copies files the agent can make sparse and huge (tests.limits).
        return run_limited([str(SHARE), NAME], env=env, timeout=60, text=False)

    def bundle_text(self, out):
        with tarfile.open(fileobj=io.BytesIO(out.stdout), mode="r:gz") as tar:
            return "".join(
                tar.extractfile(m).read().decode()
                for m in tar.getmembers() if m.isfile()
            )

    def test_bundle_has_no_appledouble_members(self):
        self.transcript('{"content": "ok"}\n')
        with tarfile.open(fileobj=io.BytesIO(self.share().stdout), mode="r:gz") as tar:
            names = [Path(m.name).name for m in tar.getmembers()]
        self.assertFalse([n for n in names if n.startswith("._")])

    def test_an_integration_that_shares_its_whole_state_has_it_all_come_along(self):
        self.transcript('{"content": "ok"}\n')
        self.add_integration("whole", share="whole")
        broker = self.nsight_home / "whole" / "sessions" / NAME
        (broker / "jobs").mkdir(parents=True)
        (broker / "jobs" / "j0007.log").write_text("ssh: connection closed\n")
        (broker / "anything.txt").write_text("kept\n")
        with tarfile.open(fileobj=io.BytesIO(self.share().stdout), mode="r:gz") as tar:
            names = tar.getnames()
            log = tar.extractfile("nsight-trace-%s/whole-broker/jobs/j0007.log" % NAME).read()
        self.assertIn("nsight-trace-%s/whole-broker/anything.txt" % NAME, names)
        self.assertEqual(log, b"ssh: connection closed\n")

    def test_an_integrations_broker_records_come_along_by_name_and_a_key_in_them_is_redacted(self):
        self.transcript('{"content": "ok"}\n')
        self.add_integration("demo", files=["pending.json"])
        broker = self.nsight_home / "demo" / "sessions" / NAME
        for rel in ["broker.log", "pin.json", "pending.json", "probed.json", "audit.jsonl",
                    "jobs/j0002.json", "jobs/j0002.log", "broker.pid", "upload.tar.gz",
                    "scratch/j0002/blob"]:
            (broker / rel).parent.mkdir(parents=True, exist_ok=True)
            (broker / rel).write_text("x\n")
        (broker / "broker.log").write_text("rejected key %s\n" % BROKER_KEY)
        with tarfile.open(fileobj=io.BytesIO(self.share().stdout), mode="r:gz") as tar:
            files = {m.name.split("/demo-broker/", 1)[1] for m in tar.getmembers()
                     if m.isfile() and "/demo-broker/" in m.name}
            log = tar.extractfile("nsight-trace-%s/demo-broker/broker.log" % NAME).read()
        self.assertEqual(files, {"broker.log", "pin.json", "pending.json", "audit.jsonl",
                                 "jobs/j0002.json", "jobs/j0002.log"})
        self.assertEqual(log, b"rejected key <REDACTED:NVIDIA API key>\n")

    def test_the_egress_logs_come_along_and_a_key_in_them_is_redacted(self):
        self.transcript('{"content": "ok"}\n')
        pod = self.nsight_home / "sessions" / NAME / "egress" / ("20261123T120000Z-" + NAME)
        pod.mkdir(parents=True)
        (pod / "tinyproxy.log").write_text("CONNECT example.com:443 refused\n")
        (pod / "proxy.log").write_text("credproxy claude POST /v1/messages?key=%s -> 200\n" % BROKER_KEY)
        os.symlink(Path(self._tmp.name) / "nowhere", pod / "tinyproxy.log.1")
        prefix = "nsight-trace-%s/egress/20261123T120000Z-%s/" % (NAME, NAME)
        with tarfile.open(fileobj=io.BytesIO(self.share().stdout), mode="r:gz") as tar:
            names = tar.getnames()
            tiny = tar.extractfile(prefix + "tinyproxy.log").read()
            proxy = tar.extractfile(prefix + "proxy.log").read()
        self.assertEqual(tiny, b"CONNECT example.com:443 refused\n")
        self.assertIn(b"<REDACTED:NVIDIA API key>", proxy)
        self.assertNotIn(prefix + "tinyproxy.log.1", names)

    def test_a_session_with_no_egress_logs_shares_without_them(self):
        self.transcript('{"content": "ok"}\n')
        out = self.share()
        self.assertEqual(out.returncode, 0, out.stderr.decode())
        with tarfile.open(fileobj=io.BytesIO(out.stdout), mode="r:gz") as tar:
            self.assertFalse([n for n in tar.getnames() if "/egress" in n])

    def assert_links_neither_followed_nor_kept(self, state_dirs):
        self.transcript('{"content": "ok"}\n')
        secret = Path(self._tmp.name) / "secret"
        secret.write_text("operator secret\n")
        for state, rel in state_dirs:
            broker = self.nsight_home / state / "sessions" / NAME
            (broker / "jobs").mkdir(parents=True)
            os.symlink(secret, broker / rel)
            os.symlink(secret, broker / "jobs" / "j0001.log")
        out = self.share()
        self.assertEqual(out.returncode, 0, out.stderr.decode())
        with tarfile.open(fileobj=io.BytesIO(out.stdout), mode="r:gz") as tar:
            self.assertFalse([m.name for m in tar.getmembers()
                              if m.issym() or m.name.endswith(("gateway.log", "broker.log",
                                                               "j0001.log"))])
        self.assertNotIn("operator secret", self.bundle_text(out))

    def test_a_link_in_an_integrations_broker_state_is_neither_followed_nor_kept(self):
        self.add_integration("demo")
        self.add_integration("other")
        self.assert_links_neither_followed_nor_kept(
            [("demo", "gateway.log"), ("other", "broker.log")])

    def test_only_the_session_state_comes_along_from_nsight(self):
        self.transcript('{"content": "ok"}\n')
        self.add_share_dirs("demo")
        state = self.sessions / NAME / ".nsight"
        for rel in ["events.jsonl", "goal.md", "summaries/0003-verify.md", "demo/op/run.yaml",
                    "host.json", "environment.json",
                    "jobs/j0001.json", "jobs/j0001.worker.log",
                    "trees/abc123/out/libcuphy.so", "meas77/libs/libB/libcuphy.so",
                    "artifacts/0003-verify/run.nsys-rep", "cache/img/ccache/x",
                    "jobs/cache-blob.tar.gz"]:
            (state / rel).parent.mkdir(parents=True, exist_ok=True)
            (state / rel).write_text("x\n")
        with tarfile.open(fileobj=io.BytesIO(self.share().stdout), mode="r:gz") as tar:
            files = {m.name.split("/session-state/", 1)[1] for m in tar.getmembers()
                     if m.isfile() and "/session-state/" in m.name}
        self.assertEqual(files, {"events.jsonl", "goal.md", "summaries/0003-verify.md",
                                 "demo/op/run.yaml", "jobs/j0001.json",
                                 "jobs/j0001.worker.log"})

    def test_the_hosts_records_come_along_not_the_clones_mount_targets(self):
        self.transcript('{"content": "ok"}\n')
        host = self.nsight_home / "sessions" / NAME
        (host / "environment.json").write_text('{"reference": "img:1"}')
        (self.sessions / NAME / ".nsight" / "environment.json").write_text('{"reference": "planted"}')
        (self.sessions / NAME / ".nsight" / "host.json").write_text('{"mounts": ["/planted"]}')
        with tarfile.open(fileobj=io.BytesIO(self.share().stdout), mode="r:gz") as tar:
            env = json.loads(tar.extractfile("nsight-trace-%s/environment.json" % NAME).read())
            host_json = json.loads(tar.extractfile("nsight-trace-%s/host.json" % NAME).read())
        self.assertEqual((env, host_json), ({"reference": "img:1"}, {"name": NAME}))

    def test_a_codex_sessions_conversations_are_its_trace(self):
        (self.nsight_home / "sessions" / NAME / "host.json").write_text(
            json.dumps({"name": NAME, "backend": "codex"}))
        rollouts = self.sessions / NAME / ".nsight" / "codex" / "sessions" / "2026" / "11" / "10"
        rollouts.mkdir(parents=True)
        (rollouts / "rollout-a.jsonl").write_text(f'{{"output": "{API_KEY}"}}\n')
        out = self.share()
        self.assertEqual(out.returncode, 0, out.stderr)
        with tarfile.open(fileobj=io.BytesIO(out.stdout), mode="r:gz") as tar:
            self.assertIn(f"nsight-trace-{NAME}/conversation/2026/11/10/rollout-a.jsonl",
                          tar.getnames())
        self.assertNotIn(API_KEY, self.bundle_text(out))

    def test_a_codex_conversations_encrypted_reasoning_is_omitted(self):
        (self.nsight_home / "sessions" / NAME / "host.json").write_text(
            json.dumps({"name": NAME, "backend": "codex"}))
        rollouts = self.sessions / NAME / ".nsight" / "codex" / "sessions" / "2026" / "11" / "11"
        rollouts.mkdir(parents=True)
        # Ciphertext whose base64url happens to hold key-shaped runs.
        blob = "gAAAAB" + "x" * 40 + "-sk-" + "A" * 30 + "_ghp_" + "B" * 36
        (rollouts / "rollout-a.jsonl").write_text(json.dumps({"type": "response_item", "payload": {
            "type": "reasoning", "encrypted_content": blob}}) + "\n")
        out = self.share()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertNotIn(b"REDACTED", out.stderr)
        text = self.bundle_text(out)
        self.assertNotIn(blob, text)
        self.assertIn('"encrypted_content": "<omitted>"', text)

    def test_a_private_transcript_directory_is_readable_in_the_bundle(self):
        self.transcript('{"content": "ok"}\n')
        (self.project / "subagents").mkdir()
        (self.project / "subagents" / "agent-a.jsonl").write_text("{}\n")
        os.chmod(self.project / "subagents", 0o700)
        os.chmod(self.project / "subagents" / "agent-a.jsonl", 0o600)
        with tarfile.open(fileobj=io.BytesIO(self.share().stdout), mode="r:gz") as tar:
            modes = {m.name.split("/conversation/", 1)[1]: m.mode for m in tar.getmembers()
                     if "/conversation/" in m.name}
        self.assertEqual(modes["subagents"] & 0o055, 0o055)
        self.assertEqual(modes["subagents/agent-a.jsonl"] & 0o044, 0o044)

    def test_a_key_shape_is_redacted_with_a_warning(self):
        stray = "nvapi-" + "Q" * 40
        self.transcript(f'{{"content": "NGC_KEY={stray}"}}\n')
        out = self.share()
        self.assertEqual(out.returncode, 0, out.stderr.decode())
        text = self.bundle_text(out)
        self.assertNotIn(stray, text)
        self.assertIn("NGC_KEY=<REDACTED:NVIDIA API key>", text)
        err = out.stderr.decode()
        self.assertIn("conversation/orch.jsonl:1: NVIDIA API key", err)
        self.assertNotIn(stray, err)

    def test_profiler_databases_in_context_are_excluded(self):
        self.transcript('{"content": "ok"}\n')
        context = self.sessions / NAME / '.nsight' / 'context'
        context.mkdir()
        for name in ('capture.nsys-rep', 'capture.ncu-rep', 'capture.nsys.sqlite'):
            (context / name).write_bytes(b'embedded environment credentials')
        (context / 'analysis.md').write_text('safe analysis\n')
        out = self.share()
        self.assertEqual(out.returncode, 0, out.stderr.decode())
        with tarfile.open(fileobj=io.BytesIO(out.stdout), mode='r:gz') as tar:
            names = tar.getnames()
        self.assertTrue(any(name.endswith('/context/analysis.md') for name in names))
        self.assertFalse(any(name.endswith(('.nsys-rep', '.ncu-rep', '.sqlite')) for name in names))


class ShareSymlinkTest(ShareRedactionTest):
    """The clone's .nsight/ and the transcripts are the agent's to write: a symlink there must
    never bring an operator file into a bundle the operator sends to others."""

    SECRET = "c2VjcmV0LWtleS1ib2R5LXRoYXQtbXVzdC1uZXZlci1sZWF2ZQ"

    def setUp(self):
        super().setUp()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.secret_dir = root / "operator-ssh"
        self.secret_dir.mkdir()
        self.secret = self.secret_dir / "id_ed25519"
        self.secret.write_text(self.SECRET + "\n")
        self.transcript('{"content": "ok"}\n')

    def members(self, out):
        with tarfile.open(fileobj=io.BytesIO(out.stdout), mode="r:gz") as tar:
            return tar.getmembers()

    def assert_no_secret(self):
        r = self.share()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(self.SECRET, self.bundle_text(r))
        members = self.members(r)
        self.assertEqual([m.name for m in members if m.issym() or m.islnk()], [])
        self.assertEqual([m.name for m in members if ".git" in m.name.split("/")], [])
        return members

    def test_a_symlinked_state_file(self):
        state = self.sessions / NAME / ".nsight"
        (state / "goal.md").symlink_to(self.secret)
        (state / "events.jsonl").write_text("{}\n")
        names = [m.name for m in self.assert_no_secret()]
        self.assertIn("nsight-trace-%s/session-state/events.jsonl" % NAME, names)

    def test_a_symlinked_state_directory_and_a_link_inside_one(self):
        state = self.sessions / NAME / ".nsight"
        self.add_share_dirs("demo")
        (state / "demo").symlink_to(self.secret_dir)
        (state / "context").mkdir()
        (state / "context" / "note.md").write_text("real\n")
        (state / "context" / "key").symlink_to(self.secret)
        (state / "context" / ".git").mkdir()
        (state / "context" / ".git" / "config").write_text("[core]\n")
        names = [m.name for m in self.assert_no_secret()]
        self.assertIn("nsight-trace-%s/session-state/context/note.md" % NAME, names)

    def test_the_operators_notes_are_bundled(self):
        notes = self.sessions / NAME / ".nsight" / "notes"
        notes.mkdir()
        (notes / "how-the-gate-works.md").write_text("the gate\n")
        names = [m.name for m in self.assert_no_secret()]
        self.assertIn("nsight-trace-%s/session-state/notes/how-the-gate-works.md" % NAME, names)

    def test_a_symlinked_dot_nsight(self):
        state = self.sessions / NAME / ".nsight"
        state.rmdir()
        (self.secret_dir / "goal.md").write_text(self.SECRET)
        state.symlink_to(self.secret_dir)
        self.assert_no_secret()

    def test_a_symlinked_job_log(self):
        jobs = self.sessions / NAME / ".nsight" / "jobs"
        jobs.mkdir()
        (jobs / "j0001.log").symlink_to(self.secret)
        (jobs / "j0002.json").write_text("{}")
        names = [m.name for m in self.assert_no_secret()]
        self.assertIn("nsight-trace-%s/session-state/jobs/j0002.json" % NAME, names)

    def sparse(self, path, size=1 << 20):
        with open(path, "wb") as f:  # small on disk (a hole), large by size
            f.truncate(size)

    def test_many_key_shaped_lines_are_redacted_in_linear_time(self):
        # 4 MiB of nvapi-... lines: a quadratic pass (counting newlines from the start for
        # every match) takes over a minute, a linear one under a second, so a 30 s bound tells
        # them apart on a loaded host. The warning must not list every one.
        line = "nvapi-" + "A" * 40 + "\n"
        self.transcript(line * ((4 << 20) // len(line)))
        started = __import__("time").monotonic()
        r = run_limited([str(SHARE), NAME], timeout=60, text=False, env={
            **os.environ, "NSIGHT_HOME": str(self.nsight_home), "NSIGHT_SESSIONS": str(self.sessions)})
        self.assertIsNone(r.stopped)
        self.assertEqual(r.returncode, 0, r.stderr[-500:])
        self.assertLess(__import__("time").monotonic() - started, 30)
        self.assertLess(len(r.stderr.splitlines()), 110)
        self.assertIn(b"more", r.stderr)
        self.assertNotIn(b"nvapi-AAAA", b"".join(
            tarfile.open(fileobj=io.BytesIO(r.stdout), mode="r:gz").extractfile(m).read()
            for m in tarfile.open(fileobj=io.BytesIO(r.stdout), mode="r:gz").getmembers()
            if m.isfile()))

    def test_redaction_out_of_time_writes_no_bundle(self):
        self.transcript('{"content": "ok"}\n')
        r = run_limited([str(SHARE), NAME], timeout=60, text=False, env={
            **os.environ, "NSIGHT_HOME": str(self.nsight_home), "NSIGHT_SESSIONS": str(self.sessions),
            "NSIGHT_SHARE_REDACT_S": "0"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b"ran out of time", r.stderr)
        self.assertEqual(r.stdout, b"")

    def test_a_share_that_fails_leaves_no_bundle_behind(self):
        out = Path(self._tmp.name) / "out"
        out.mkdir()
        env = {**os.environ, "NSIGHT_HOME": str(self.nsight_home), "NSIGHT_SESSIONS": str(self.sessions),
               "NSIGHT_LIBEXEC": str(REPO_ROOT / "libexec"), "HOME": self._tmp.name}
        self.transcript('{"content": "ok"}\n')
        r = run_limited(["bash", str(NSIGHT), "session", "share", NAME, str(out)], timeout=60,
                        env={**env, "NSIGHT_SHARE_REDACT_S": "0"})  # redaction out of time
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(list(out.iterdir()), [])
        r = run_limited(["bash", str(NSIGHT), "session", "share", NAME, str(out)], timeout=60,
                        env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        [bundle] = list(out.iterdir())
        self.assertTrue(bundle.name.endswith(".tar.gz") and bundle.stat().st_size > 0)

    def test_the_bundle_is_capped(self):
        # Capped at 64 KiB here (NSIGHT_SHARE_MAX_BYTES) against a 1 MiB sparse file: never a
        # real huge file in the test's tmp.
        (self.sessions / NAME / ".nsight" / "context").mkdir()
        self.sparse(self.sessions / NAME / ".nsight" / "context" / "big.bin")
        env = {**os.environ, "NSIGHT_HOME": str(self.nsight_home), "NSIGHT_SESSIONS": str(self.sessions),
               "NSIGHT_SHARE_MAX_BYTES": str(64 << 10)}
        r = run_limited([str(SHARE), NAME], env=env, timeout=60, text=False)
        self.assertIsNone(r.stopped)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(b"big.bin", b"".join(m.name.encode() for m in self.members(r)))
        self.sparse(self.project / "huge.jsonl")
        r = run_limited([str(SHARE), NAME], env=env, timeout=60, text=False)
        self.assertIsNone(r.stopped)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b"byte limit", r.stderr)

    def test_a_symlink_in_the_transcripts(self):
        (self.project / "subagents").mkdir()
        (self.project / "subagents" / "agent-1.jsonl").symlink_to(self.secret)
        (self.project / "memory").symlink_to(self.secret_dir)
        names = [m.name for m in self.assert_no_secret()]
        self.assertIn("nsight-trace-%s/conversation/orch.jsonl" % NAME, names)


if __name__ == "__main__":
    unittest.main()
