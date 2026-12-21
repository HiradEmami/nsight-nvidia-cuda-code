#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Where a session's broker sockets are bound: the clone's .nsight, or, where podman runs in a VM and the
sockets are forwarded into it (libexec/nsight-socket-forward), a host-only directory named by
NSIGHT_BROKER_BIND_DIR. The agent can alter the clone, so a forward must not point into it: a socket the
agent swapped for a link to another of the operator's sockets would be reached through the VM.
"""
import os
import socket
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "libexec"))
from nsightbrokers import lifecycle, server  # noqa: E402


class Broker:
    def handle(self, request):
        return {"ok": True}


class BindDir(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.clone = self.base / "clone"
        (self.clone / ".nsight").mkdir(parents=True)
        self.bind = self.base / "host-only"

    def test_a_server_binds_in_the_bind_directory_and_not_in_the_clone(self):
        with mock.patch.dict(os.environ, {"NSIGHT_BROKER_BIND_DIR": str(self.bind)}):
            srv = server.bind(self.clone / ".nsight" / "demo.sock", Broker(), "test")
        self.addCleanup(srv.server_close)
        sock = self.bind / "demo.sock"
        self.assertTrue(stat.S_ISSOCK(os.lstat(sock).st_mode))
        self.assertFalse((self.clone / ".nsight" / "demo.sock").exists())
        self.assertEqual(stat.S_IMODE(os.lstat(self.bind).st_mode), 0o700)  # the operator's alone
        self.assertEqual(stat.S_IMODE(os.lstat(sock).st_mode), 0o600)

    def test_a_server_binds_in_the_clone_when_there_is_no_bind_directory(self):
        os.environ.pop("NSIGHT_BROKER_BIND_DIR", None)
        srv = server.bind(self.clone / ".nsight" / "demo.sock", Broker(), "test")
        self.addCleanup(srv.server_close)
        self.assertTrue(stat.S_ISSOCK(os.lstat(self.clone / ".nsight" / "demo.sock").st_mode))

    def test_a_bind_directory_that_is_a_link_is_refused(self):
        self.bind.parent.mkdir(exist_ok=True)
        os.symlink(self.clone, self.bind)
        with mock.patch.dict(os.environ, {"NSIGHT_BROKER_BIND_DIR": str(self.bind)}):
            with self.assertRaises(SystemExit):
                server.bind(self.clone / ".nsight" / "demo.sock", Broker(), "test")

    def test_a_stale_socket_is_removed_from_the_bind_directory(self):
        self.bind.mkdir(mode=0o700)
        stale = socket.socket(socket.AF_UNIX)
        stale.bind(str(self.bind / "demo.sock"))
        stale.close()
        with mock.patch.dict(os.environ, {"NSIGHT_BROKER_BIND_DIR": str(self.bind)}):
            lifecycle.remove_stale_socket(self.clone, "demo.sock")
        self.assertFalse((self.bind / "demo.sock").exists())

    def test_a_stale_socket_in_the_clone_is_left_alone_when_the_sockets_are_bound_elsewhere(self):
        stale = socket.socket(socket.AF_UNIX)
        stale.bind(str(self.clone / ".nsight" / "demo.sock"))
        stale.close()
        self.bind.mkdir(mode=0o700)
        with mock.patch.dict(os.environ, {"NSIGHT_BROKER_BIND_DIR": str(self.bind)}):
            lifecycle.remove_stale_socket(self.clone, "demo.sock")
        self.assertTrue((self.clone / ".nsight" / "demo.sock").exists())


if __name__ == "__main__":
    unittest.main()
