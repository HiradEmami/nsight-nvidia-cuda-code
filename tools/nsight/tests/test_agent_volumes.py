#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""bin/nsight's _agent_volumes: what the host bind-mounts into the agent's container. Paths in
the agent's clone are the agent's to make symlinks of, and podman follows them: a planted
link must never mount a host file or directory the agent could not otherwise reach.
"""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.helpers import bash_functions

REPO = Path(__file__).resolve().parent.parent

NAME = "calm-wide-river"


class AgentVolumes(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name).resolve()
        self.home, self.sessions = base / "home", base / "sessions"
        self.nsight = self.sessions / NAME / ".nsight"
        (self.nsight / "skills" / "good").mkdir(parents=True)
        self.host = self.home / "sessions" / NAME
        self.host.mkdir(parents=True)
        (self.host / "host.json").write_text("{}")
        (self.host / "environment.json").write_text("{}")
        self.secret = base / "ssh"
        self.secret.mkdir()
        (self.secret / "id_ed25519").write_text("KEY")

    def launch(self, running=False, mode="rw"):
        src = ("set -euo pipefail\nNSIGHT_HOME=%s\nSESSIONS_DIR=%s\nLIBEXEC_DIR=%s\n"
               'export NSIGHT_HOME NSIGHT_SESSIONS="$SESSIONS_DIR"\n') % (
            self.home, self.sessions, REPO / "libexec")
        src += 'die() { echo "nsight: $*" >&2; exit 1; }\n'
        src += "_agent_running() { %s; }\n" % ("true" if running else "false")
        src += bash_functions("_host_json", "_hostrec", "_transcript_dir", "_meters_dir",
                         "_agent_volumes")
        src += '\nvol_args=()\n_agent_volumes "%s" %s\nprintf "%%s\\0" "${vol_args[@]}"\n' % (
            NAME, mode)
        return subprocess.run(["bash", "-c", src], capture_output=True, text=True, timeout=30)

    def volumes(self, running=False, mode="rw"):
        r = self.launch(running, mode)
        self.assertEqual(r.returncode, 0, r.stderr)
        return [a for a in r.stdout.split("\0")[:-1] if a != "-v"]

    def assert_no_secret(self, vols):
        for v in vols:  # where podman, following symlinks, would take the mount from
            src = os.path.realpath(v.split(":")[0])
            self.assertFalse(src.startswith(str(self.secret)), v)

    def test_honest_skills_and_the_host_environment_record(self):
        vols = self.volumes()
        self.assertIn("%s/skills/good:/home/nsight-user/.nsight-sessions/%s/.claude/skills/good:rw"
                      % (self.nsight, NAME), vols)
        self.assertIn("%s/environment.json:/home/nsight-user/.nsight-sessions/%s/.nsight/"
                      "environment.json:ro" % (self.host, NAME), vols)

    def test_the_hosts_provider_env_is_mounted_read_only_from_the_host_directory(self):
        vols = self.volumes()
        self.assertIn("%s/provider.env:/etc/nsight/provider.env:ro" % self.host, vols)
        self.assertFalse([v for v in vols if v.startswith(str(self.sessions))
                          and "provider.env" in v])

    def test_a_codex_providers_config_is_mounted_only_when_the_host_wrote_one(self):
        self.assertFalse([v for v in self.volumes() if "codex.toml" in v])
        (self.host / "codex.toml").write_text("# nsight: model provider\n")
        self.assertIn("%s/codex.toml:/etc/nsight/codex.toml:ro" % self.host, self.volumes())

    def test_what_integrations_give_the_agent_is_mounted_only_when_the_host_made_it(self):
        self.assertFalse([v for v in self.volumes() if "env.d" in v])
        (self.host / "env.d").mkdir()
        self.assertIn("%s/env.d:/etc/nsight/env.d:ro" % self.host, self.volumes())

    def test_a_symlinked_environment_json_in_the_clone(self):
        (self.nsight / "environment.json").symlink_to(self.secret / "id_ed25519")
        (self.host / "environment.json").unlink()
        self.assert_no_secret(self.volumes())

    def test_a_symlinked_skill(self):
        (self.nsight / "skills" / "evil").symlink_to(self.secret)
        vols = self.volumes()
        self.assert_no_secret(vols)
        self.assertFalse([v for v in vols if "/skills/evil:" in v])

    def test_a_symlinked_skills_dir_or_dot_nsight(self):
        (self.nsight / "skills" / "good").rmdir()
        (self.nsight / "skills").rmdir()
        (self.nsight / "skills").symlink_to(self.base_dir_with_a_skill())
        self.assert_no_secret(self.volumes())

    def base_dir_with_a_skill(self):
        (self.secret / "x").mkdir()
        return self.secret

    def test_no_skill_mount_while_the_agent_runs(self):
        vols = self.volumes(running=True)
        self.assertFalse([v for v in vols if "/.claude/skills/" in v])

    def test_launch_mounts_meters_dir_read_only(self):
        mount = "%s/meters:/home/nsight-user/.nsight-sessions/%s/.nsight/meters:ro" % (self.host, NAME)
        for mode in ("rw", "ro"):  # the session's agent and a review's
            with self.subTest(mode=mode):
                vols = self.volumes(mode=mode)
                self.assertIn(mount, vols)
                self.assertEqual([v for v in vols if "/meters" in v], [mount])
                meters = self.host / "meters"
                self.assertTrue(meters.is_dir() and not meters.is_symlink())
                self.assertEqual(meters.stat().st_mode & 0o777, 0o700)

    def test_an_existing_meters_dir_is_kept_and_made_private(self):
        (self.host / "meters").mkdir(mode=0o755)
        (self.host / "meters").chmod(0o755)
        (self.host / "meters" / "modal.json").write_text("{}")
        self.volumes()
        self.assertEqual((self.host / "meters").stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.host / "meters" / "modal.json").read_text(), "{}")

    def test_a_symlinked_meters_dir_is_refused_and_not_followed(self):
        self.secret.chmod(0o755)
        (self.host / "meters").symlink_to(self.secret)
        r = self.launch()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("symlink", r.stderr)
        self.assertNotIn(str(self.secret), r.stdout)
        self.assertEqual(self.secret.stat().st_mode & 0o777, 0o755)  # never chmod'ed

    def test_meters_dir_creates_the_inference_directory_0700_and_refuses_a_symlink(self):
        vols = self.volumes()
        inference = self.host / "meters" / "inference"
        self.assertTrue(inference.is_dir() and not inference.is_symlink())
        self.assertEqual(inference.stat().st_mode & 0o777, 0o700)
        # The agent reads it through the read-only meters mount: no mount of its own.
        self.assertFalse([v for v in vols if "inference" in v])
        inference.chmod(0o755)
        self.volumes()
        self.assertEqual(inference.stat().st_mode & 0o777, 0o700)
        inference.rmdir()
        self.secret.chmod(0o755)
        inference.symlink_to(self.secret)
        r = self.launch()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("symlink", r.stderr)
        self.assertEqual(self.secret.stat().st_mode & 0o777, 0o755)  # never chmod'ed
        inference.unlink()
        inference.write_text("")
        r = self.launch()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not a directory", r.stderr)

    def test_prices_json_is_mounted_read_only_when_present_and_skipped_when_absent_or_a_symlink(self):
        mount = "%s/prices.json:/home/nsight-user/.nsight-sessions/%s/.nsight/prices.json:ro" % (self.host, NAME)
        for mode in ("rw", "ro"):  # the session's agent and a review's
            with self.subTest(mode=mode):
                prices = self.host / "prices.json"
                self.assertFalse([v for v in self.volumes(mode=mode) if "prices.json" in v])
                prices.write_text("{}")
                vols = self.volumes(mode=mode)
                self.assertIn(mount, vols)
                self.assertEqual([v for v in vols if "prices.json" in v], [mount])
                prices.unlink()
                prices.symlink_to(self.secret / "id_ed25519")
                vols = self.volumes(mode=mode)
                self.assertFalse([v for v in vols if "prices.json" in v])
                self.assert_no_secret(vols)
                prices.unlink()
                prices.mkdir()
                self.assertFalse([v for v in self.volumes(mode=mode) if "prices.json" in v])
                prices.rmdir()


if __name__ == "__main__":
    unittest.main()
