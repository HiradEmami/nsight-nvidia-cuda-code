#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""bin/nsight keeps a pod's egress record: _pod_teardown copies the proxy's logs into
$NSIGHT_HOME/sessions/<session>/egress/ after the pod stops and before it is removed (_save_egress),
each file capped and the session's total pruned oldest first.
"""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.helpers import bash_functions

# A podman whose proxy container exists when $EXISTS is set: `cp` writes tinyproxy's log (and
# its rotated one with $ROTATED), `logs` prints $PROXY_OUTPUT.
PODMAN = r'''podman() {
    echo "podman $1 $2" >> "$LOG"
    case "$1 $2" in
        "container exists") [ -n "${EXISTS:-}" ] ;;
        "cp "*) printf 'CONNECT example.com:443\n' > "$3/tinyproxy.log"
                if [ -n "${ROTATED:-}" ]; then printf 'older\n' > "$3/tinyproxy.log.1"; fi ;;
        "logs "*) printf '%s' "${PROXY_OUTPUT:-credproxy claude POST /v1/messages -> 200}" ;;
    esac
}
'''


class EgressSave(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.home = self.base / "home"
        self.log = self.base / "log"
        self.egress = self.home / "sessions" / "s1" / "egress"

    def bash(self, body, file_bytes=8 << 20, session_kib=64 << 10, **env):
        src = ("set -euo pipefail\nNSIGHT_HOME=%s\nLOG=%s\nEGRESS_FILE_BYTES=%d\nEGRESS_SESSION_KIB=%d\n"
               "_integration_sessions() { :; }\n_forward_sockets() { :; }\n"
               % (self.home, self.log, file_bytes, session_kib))
        src += PODMAN + bash_functions("_save_egress", "_pod_teardown") + "\n" + body
        return subprocess.run(["bash", "-c", src], capture_output=True, text=True, timeout=30,
                              env={**os.environ, **env})

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def saved(self):
        return sorted(self.egress.iterdir()) if self.egress.exists() else []

    def test_teardown_keeps_the_proxys_logs_between_stop_and_rm(self):
        r = self.bash("_pod_teardown s1", EXISTS="1", ROTATED="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls(), ["podman pod stop", "podman container exists",
                                        "podman cp nsight-s1-proxy:/var/log/tinyproxy/.",
                                        "podman logs nsight-s1-proxy", "podman pod rm"])
        [d] = self.saved()
        self.assertRegex(d.name, r"^\d{8}T\d{6}Z-s1$")
        self.assertEqual(sorted(p.name for p in d.iterdir()),
                         ["proxy.log", "tinyproxy.log", "tinyproxy.log.1"])
        self.assertEqual((d / "proxy.log").read_text(), "credproxy claude POST /v1/messages -> 200")

    def test_a_review_pods_logs_go_to_its_sessions_directory(self):
        r = self.bash("_pod_teardown s1-review s1", EXISTS="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("podman cp nsight-s1-review-proxy:/var/log/tinyproxy/.", self.calls())
        [d] = self.saved()
        self.assertTrue(d.name.endswith("-s1-review"), d.name)

    def test_no_proxy_container_keeps_nothing(self):
        r = self.bash("_pod_teardown s1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.saved(), [])
        self.assertNotIn("podman cp", " ".join(self.calls()))

    def test_the_proxys_output_keeps_its_newest_bytes(self):
        r = self.bash("_save_egress nsight-s1 s1", file_bytes=100, EXISTS="1",
                      PROXY_OUTPUT="old " * 1000 + "newest")
        self.assertEqual(r.returncode, 0, r.stderr)
        [d] = self.saved()
        out = (d / "proxy.log").read_text()
        self.assertEqual(len(out), 100)
        self.assertTrue(out.endswith("newest"))

    def test_the_oldest_records_go_once_the_session_holds_too_much(self):
        for name in ("20200101T000000Z-s1", "20210101T000000Z-s1", "20220101T000000Z-s1"):
            (self.egress / name).mkdir(parents=True)
            (self.egress / name / "tinyproxy.log").write_bytes(b"x" * (30 << 10))
        r = self.bash("_save_egress nsight-s1 s1", session_kib=100, EXISTS="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        names = [d.name for d in self.saved()]
        self.assertEqual(names[:2], ["20210101T000000Z-s1", "20220101T000000Z-s1"])
        self.assertEqual(len(names), 3)  # the oldest went; the new one is kept

    def test_the_new_record_is_kept_even_when_it_alone_is_too_much(self):
        (self.egress / "20200101T000000Z-s1").mkdir(parents=True)
        r = self.bash("_save_egress nsight-s1 s1", session_kib=1, EXISTS="1",
                      PROXY_OUTPUT="y" * (8 << 10))
        self.assertEqual(r.returncode, 0, r.stderr)
        [d] = self.saved()
        self.assertTrue((d / "proxy.log").exists())


if __name__ == "__main__":
    unittest.main()
