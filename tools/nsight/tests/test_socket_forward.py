#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""libexec/nsight-socket-forward: where podman runs in a VM (macOS) a container cannot connect to a
host unix socket, so each broker socket a session's helpers made in the clone is forwarded into
the VM over ssh (a stream-local forward), and the agent's container gets the VM's directory of sockets
mounted. The brokers bind in a host-only directory (NSIGHT_BROKER_BIND_DIR), never in the clone: the agent
can alter the clone, so a forward must not point into it. One supervised ssh per session; it is
restarted when it drops. These tests run
the tool with a fake `podman machine inspect` and a fake `ssh` that keeps its forwards as files
under a fake VM root.
"""
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / "libexec" / "nsight-socket-forward"

PODMAN = '''#!/usr/bin/env python3
import json, sys
if sys.argv[1:3] == ["machine", "inspect"]:
    print(json.dumps([{"Name": "m", "SSHConfig": {"IdentityPath": "/keys/id", "Port": 4242,
                                                  "RemoteUsername": "core"}}]))
else:
    sys.exit(1)
'''

# Forwards (-N -R VM:HOST) become empty files under $FAKE_VM_ROOT while the process lives; any other
# command runs in a shell with /run/user rewritten into the fake VM and `test -S` as `test -e`.
SSH = '''#!/usr/bin/env python3
import json, os, signal, subprocess, sys, time
args = sys.argv[1:]
root = os.environ["FAKE_VM_ROOT"]
with open(os.environ["FAKE_SSH_LOG"], "a") as f:
    f.write(json.dumps(args) + "\\n")
dest = next(i for i, a in enumerate(args) if a.endswith("@localhost"))
opts, cmd = args[:dest], args[dest + 1:]
if "-N" in opts:
    made = []
    for i, a in enumerate(opts):
        if a == "-R":
            path = root + opts[i + 1].split(":")[0]
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "w").close()
            made.append(path)
    def bye(*_):
        for m in made:
            if os.path.exists(m):
                os.unlink(m)
        sys.exit(0)
    signal.signal(signal.SIGTERM, bye)
    time.sleep(3600)
elif " ".join(cmd) == "id -u":  # the VM's user is 502, whoever runs the test
    print(502)
else:
    line = " ".join(cmd).replace("/run/user/", root + "/run/user/").replace("test -S", "test -e")
    sys.exit(subprocess.run(["sh", "-c", line]).returncode)
'''

DESCRIPTOR = ('name = "%(n)s"\ndescription = "x"\n[broker]\n'
              'state = "%(n)s/sessions"\n')


class Forward(unittest.TestCase):
    def setUp(self):
        # A unix socket's path is at most 104 bytes on macOS, and its default temp directory
        # is most of that.
        self._tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.clone = self.base / "sessions" / "sess1"
        (self.clone / ".nsight").mkdir(parents=True)
        self.roots = self.base / "integrations"
        self.vm = self.base / "vm"
        self.bin = self.base / "bin"
        self.bin.mkdir()
        for name, text in (("podman", PODMAN), ("ssh", SSH)):
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        self.ssh_log = self.base / "ssh.log"
        self.sockets = []
        self.addCleanup(self.stop_everything)

    def stop_everything(self):
        self.tool("stop", "sess1")
        for s in self.sockets:
            s.close()

    def env(self, **extra):
        env = dict(os.environ, PATH="%s:%s" % (self.bin, os.environ["PATH"]),
                   NSIGHT_HOME=str(self.base / "nsight"), NSIGHT_INTEGRATIONS=str(self.roots),
                   FAKE_VM_ROOT=str(self.vm), FAKE_SSH_LOG=str(self.ssh_log),
                   NSIGHT_FORWARD_SOCKETS="1")
        env.update(extra)
        return env

    def tool(self, *args, **extra):
        return subprocess.run([sys.executable, str(TOOL), *args], capture_output=True, text=True,
                              env=self.env(**extra), timeout=60)

    def integration(self, name):
        d = self.roots / name
        d.mkdir(parents=True)
        (d / "integration.toml").write_text(DESCRIPTOR % {"n": name})

    def hostdir(self):
        return Path(self.tool("hostdir", "sess1").stdout.strip())

    def listening(self, name):
        """The broker of `name` is up: a socket in the host-only directory the forwarder names."""
        s = socket.socket(socket.AF_UNIX)
        s.bind(str(self.hostdir() / ("%s.sock" % name)))
        s.listen(1)
        self.sockets.append(s)

    def forwards(self):
        """The -R specs of every long-lived ssh the tool started, in order."""
        out = []
        if self.ssh_log.exists():
            for line in self.ssh_log.read_text().splitlines():
                a = json.loads(line)
                if "-N" in a:
                    out.append(sorted(a[i + 1] for i, x in enumerate(a) if x == "-R"))
        return out

    def daemon_pid(self):
        return int((self.base / "nsight" / "forward" / "sess1" / "pid").read_text())

    def test_each_live_broker_socket_is_forwarded_to_a_socket_in_the_vm(self):
        self.integration("demo")
        self.listening("demo")
        r = self.tool("start", "sess1")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        vm_sock = "/run/user/502/nsight/sess1/demo.sock"
        self.assertEqual(self.forwards(), [["%s:%s" % (vm_sock, self.hostdir() / "demo.sock")]])
        self.assertTrue((self.vm / vm_sock.lstrip("/")).exists())
        self.assertEqual(self.tool("mounts", "sess1").stdout, "/run/user/502/nsight/sess1\n")

    def test_the_tunnel_is_kept_alive_and_fails_loudly_when_a_forward_cannot_be_made(self):
        self.integration("demo")
        self.listening("demo")
        self.tool("start", "sess1")
        [line] = [json.loads(l) for l in self.ssh_log.read_text().splitlines() if "-N" in json.loads(l)]
        joined = " ".join(line)
        for option in ("ExitOnForwardFailure=yes", "ServerAliveInterval=15", "ServerAliveCountMax=3",
                       "StrictHostKeyChecking=no", "UserKnownHostsFile=/dev/null"):
            self.assertIn(option, joined)
        self.assertIn("-i /keys/id", joined)
        self.assertIn("-p 4242", joined)
        self.assertIn("core@localhost", joined)

    def test_the_sockets_are_bound_in_a_directory_only_the_operator_can_enter(self):
        d = self.hostdir()
        self.assertEqual(d, self.base / "nsight" / "forward" / "sess1" / "sockets")
        self.assertEqual(stat.S_IMODE(os.lstat(d).st_mode), 0o700)
        self.assertFalse(str(d).startswith(str(self.clone)))

    def test_nothing_in_the_clone_can_redirect_a_forward(self):
        """The agent owns the clone. A link it plants where a broker's socket was is not consulted:
        the forward's target is in the host-only directory."""
        self.integration("demo")
        self.listening("demo")
        os.symlink("/var/run/some-other-operator-socket", self.clone / ".nsight" / "demo.sock")
        self.tool("start", "sess1")
        [spec] = self.forwards()[0]
        self.assertNotIn(str(self.clone), spec)
        self.assertTrue(spec.endswith(str(self.hostdir() / "demo.sock")))

    def test_a_socket_only_in_the_clone_is_not_forwarded(self):
        self.integration("demo")
        s = socket.socket(socket.AF_UNIX)
        s.bind(str(self.clone / ".nsight" / "demo.sock"))
        s.listen(1)
        self.sockets.append(s)
        self.tool("start", "sess1")
        self.assertEqual(self.forwards(), [])

    def test_a_restart_of_the_tunnel_does_not_remove_the_brokers_sockets(self):
        self.integration("demo")
        self.integration("mail")
        self.listening("demo")
        self.tool("start", "sess1")
        self.listening("mail")
        self.tool("start", "sess1")  # replaces the tunnel with one that carries both
        self.assertTrue((self.hostdir() / "demo.sock").exists())
        self.assertTrue((self.hostdir() / "mail.sock").exists())

    def test_a_second_start_with_the_same_sockets_keeps_the_same_tunnel(self):
        self.integration("demo")
        self.listening("demo")
        self.tool("start", "sess1")
        pid = self.daemon_pid()
        self.tool("start", "sess1")
        self.assertEqual(self.daemon_pid(), pid)
        self.assertEqual(len(self.forwards()), 1)

    def test_a_socket_that_appears_later_is_added_by_the_next_start(self):
        self.integration("demo")
        self.integration("mail")
        self.listening("demo")
        self.tool("start", "sess1")
        self.listening("mail")
        self.tool("start", "sess1")
        self.assertEqual(len(self.forwards()[-1]), 2)
        self.assertEqual(self.tool("mounts", "sess1").stdout, "/run/user/502/nsight/sess1\n")
        self.assertTrue((self.vm / "run/user/502/nsight/sess1/mail.sock").exists())

    def test_a_tunnel_that_drops_is_made_again_with_the_same_forwards(self):
        self.integration("demo")
        self.listening("demo")
        self.tool("start", "sess1")
        victim = next(p for p in self.children(self.daemon_pid()))
        os.kill(victim, signal.SIGKILL)  # the ssh dies without cleaning up its forward
        deadline = time.time() + 30
        while time.time() < deadline and len(self.forwards()) < 2:
            time.sleep(0.2)
        self.assertEqual(len(self.forwards()), 2)
        self.assertEqual(self.forwards()[0], self.forwards()[1])
        self.assertTrue((self.vm / "run/user/502/nsight/sess1/demo.sock").exists())

    @staticmethod
    def children(pid):
        out = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout
        return [int(p) for p in out.split()]

    def test_stop_ends_the_tunnel_and_clears_the_vm_and_the_state(self):
        self.integration("demo")
        self.listening("demo")
        self.tool("start", "sess1")
        pid = self.daemon_pid()
        r = self.tool("stop", "sess1")
        self.assertEqual(r.returncode, 0)
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except OSError:
                break
            time.sleep(0.1)
        else:
            self.fail("the tunnel's supervisor is still running")
        self.assertFalse((self.vm / "run/user/502/nsight/sess1").exists())
        self.assertFalse((self.base / "nsight" / "forward" / "sess1").exists())  # the sockets' directory too
        self.assertEqual(self.tool("mounts", "sess1").stdout, "")

    def test_no_live_socket_starts_nothing(self):
        self.integration("demo")  # its helper has not started: no socket in the clone
        r = self.tool("start", "sess1")
        self.assertEqual((r.returncode, r.stderr, self.forwards()), (0, "", []))
        self.assertEqual(self.tool("mounts", "sess1").stdout, "")

    def test_it_does_nothing_where_podman_is_not_in_a_vm(self):
        self.integration("demo")
        self.listening("demo")
        r = self.tool("start", "sess1", NSIGHT_FORWARD_SOCKETS="0")
        self.assertEqual((r.returncode, r.stderr, self.forwards()), (0, "", []))
        self.assertEqual(self.tool("mounts", "sess1", NSIGHT_FORWARD_SOCKETS="0").stdout, "")

    def test_off_a_vm_there_is_no_host_directory_and_the_brokers_bind_in_the_clone(self):
        r = self.tool("hostdir", "sess1", NSIGHT_FORWARD_SOCKETS="0")
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.assertFalse((self.base / "nsight" / "forward").exists())

    def test_a_vm_that_cannot_be_reached_is_a_warning_not_a_refusal(self):
        self.integration("demo")
        self.listening("demo")
        (self.bin / "podman").write_text("#!/bin/sh\nexit 1\n")
        r = self.tool("start", "sess1")
        self.assertEqual(r.returncode, 0)
        self.assertIn("could not forward", r.stderr)
        self.assertEqual(self.tool("mounts", "sess1").stdout, "")

    def test_the_arguments_are_checked(self):
        for args in ((), ("start",), ("start", "sess1", "/c"), ("mounts",), ("hostdir",), ("nonsense", "sess1"),
                      ("start", "../x"), ("start", "sess1\n"), ("hostdir", "sess1\n"), ("stop", ".."), ("stop", ""),
                      ("hostdir", "Odd.Name"), ("start", "a..b")):
            with self.subTest(args=args):
                r = self.tool(*args)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn("usage", r.stderr)


if __name__ == "__main__":
    unittest.main()
