# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The session helper every integration's host/session is: it starts, stops, removes and
reports one session's broker.

  start NAME CLONE   start the broker when the integration is configured; a no-op otherwise
  stop NAME          stop the broker (and what stop_extra removes)
  remove NAME        stop it and delete the session's broker state
  status NAME        print running / stopped / not-configured / unavailable

A host/session script makes one SessionHelper (an integration whose broker needs the operator's
credential file and its own Python environment: venv_helper) and calls its main; that kind of
integration's host/status is venv_status. The helper holds what every
integration does alike: one start at a time per session (a lock in its state dir), a stale
socket removed before the broker starts, the broker spawned in its own session with its output
appended to state/broker.log and its pid in state/broker.pid, ready once something accepts
connections on its socket (reached without following a symlink in the agent's .nsight), a broker
that does not bind in time stopped, a stop that sends SIGTERM and then SIGKILL, what the
session keeps on the substrate removed (forget), and state removed without following a symlink
(a job may leave trees it made unreadable). Constants read from the environment (NSIGHT_HOME, the
test hooks, the wait times) are read by the scripts: a test re-executes a script under a
patched environ, which a cached module would not see.
"""
import fcntl
import os
import signal
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

import nsight_integrations
import nsight_proc
import nsight_safefs

from .wire import BIND_DIR_ENV
from .validate import SESSION_RE

# How long a session's remove waits for its broker launcher to remove what the session keeps on
# the substrate (--forget).
FORGET_WAIT_S = 600


def remove_stale_socket(clone, sockname):
    """A stale socket from a crashed or killed broker, removed from the directory the sockets are
    bound in: the clone's own .nsight (walked without following a symlink: the clone is the agent's),
    or the host-only bind directory."""
    try:
        bind = os.environ.get(BIND_DIR_ENV)
        root = nsight_safefs.open_root(bind or clone)
        try:
            nsight_dir = os.dup(root) if bind else nsight_safefs.walk_dir(root, (".nsight",))
            try:
                st = os.stat(sockname, dir_fd=nsight_dir, follow_symlinks=False)
                if stat.S_ISSOCK(st.st_mode):
                    os.unlink(sockname, dir_fd=nsight_dir)
            finally:
                os.close(nsight_dir)
        finally:
            os.close(root)
    except (ValueError, OSError):
        pass


def accepting(clone, sockname):
    """Whether something accepts connections on the session's socket (a stale file does not).
    In the clone's .nsight (the agent's) the socket is reached by its bare name from inside the
    directory, opened without following a symlink (a short path, whatever the clone's is); in the
    host-only bind directory, by its path."""
    bind = os.environ.get(BIND_DIR_ENV)
    dirfd = None
    try:
        if not bind:
            root = nsight_safefs.open_root(clone)
            try:
                dirfd = nsight_safefs.walk_dir(root, (".nsight",))
            finally:
                os.close(root)
        c = socket.socket(socket.AF_UNIX)
        try:
            c.settimeout(2)
            if bind:
                c.connect(str(Path(bind) / sockname))
            else:
                _connect_in(c, dirfd, sockname)
            return True
        finally:
            c.close()
    except (ValueError, OSError):
        return False
    finally:
        if dirfd is not None:
            os.close(dirfd)


def _connect_in(sock, dirfd, name):
    """Connect `sock` to the unix socket NAME in the directory DIRFD names, from inside it, as the
    brokers bind it (by name). The working directory is the process's: the helper is one thread
    and leaves the directory it was in."""
    here = os.open(".", os.O_RDONLY)
    try:
        os.fchdir(dirfd)
        sock.connect(name)
    finally:
        os.fchdir(here)
        os.close(here)


def discard(path):
    """Unlink path; a missing or unremovable file is not an error."""
    try:
        path.unlink()
    except OSError:
        pass


def _signal(pid, sig):
    try:
        os.kill(pid, sig)
    except OSError:
        pass


class SessionHelper:
    """One integration's session helper.

      name        the integration's name: its messages start with nsight-<name>-session, and its
                  broker's socket is the clone's nsight_integrations.broker_socket(name)
      title       the integration, as a message names it ("<Name>")
      what        what the session gets from it, as a message names it ("<Name> jobs")
      sessions    the directory of its sessions' broker state ($NSIGHT_HOME/<name>/sessions)
      broker      the broker launcher; command(name, clone) is the argv that starts it
                  (default: python, broker, --session NAME, --clone CLONE)
      configured  () -> None when the broker can start, or (word, why): status prints `word`.
                  "not-configured": start says `why` (None: nothing); "unavailable" (the host
                  cannot run it): start is silent and status says `why` on stderr
      python      () -> the interpreter the broker runs under (default: this one)
      stop_extra  (name) -> None: what a stopped broker leaves that stop also removes
      forget      remove runs the broker launcher with --forget first (what the session keeps
                  on the substrate: its kept builds); what is left is named, and the session's
                  state is removed all the same
      start_wait_s, stop_wait_s
    """

    def __init__(self, name, title, what, *, sessions, broker, configured=lambda: None,
                 python=lambda: sys.executable, command=None, stop_extra=None, forget=False,
                 start_wait_s=15, stop_wait_s=75):
        self.prog, self.title, self.what = "nsight-%s-session" % name, title, what
        self.socket = Path(nsight_integrations.broker_socket(name)).name
        self.sessions, self.broker = Path(sessions), broker
        self.configured, self.python = configured, python
        self.command = command or (lambda name, clone: [
            str(self.python()), str(self.broker), "--session", name, "--clone", str(clone)])
        self.stop_extra, self.forget = stop_extra, forget
        self.START_WAIT_S, self.STOP_WAIT_S = start_wait_s, stop_wait_s

    def say(self, text):
        print("%s: %s" % (self.prog, text), file=sys.stderr)

    def state_dir(self, name):
        if not SESSION_RE.fullmatch(name):
            raise SystemExit("%s: bad session name: %r" % (self.prog, name))
        return self.sessions / name

    def broker_pid(self, name):
        """The pid of this session's running broker, or None."""
        return nsight_proc.broker_pid(self.state_dir(name), name, str(self.broker))

    def start(self, name, clone):
        # Running already: configured() can cost a second, and a reattach would wait for it. A
        # bad name is not looked up here: the config gate below still comes before the name check.
        if SESSION_RE.fullmatch(name) and self.broker_pid(name):
            return 0
        gate = self.configured()
        if gate is not None:
            if gate[0] == "not-configured" and gate[1]:
                self.say("%s are unavailable for this session: %s" % (self.what, gate[1]))
            return 0
        state = self.state_dir(name)
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(state / "start.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)  # one start at a time per session
            if self.broker_pid(name):
                return 0
            remove_stale_socket(Path(clone), self.socket)
            with open(state / "broker.log", "ab") as log:
                proc = subprocess.Popen(self.command(name, clone), stdin=subprocess.DEVNULL,
                                        env=nsight_integrations.host_env(),
                                        stdout=log, stderr=log, start_new_session=True)
            (state / "broker.pid").write_text("%d\n" % proc.pid)
            deadline = time.monotonic() + self.START_WAIT_S
            while time.monotonic() < deadline and proc.poll() is None:
                if accepting(clone, self.socket):
                    return 0
                time.sleep(0.1)
            # a broker that binds after this has given up would serve a session without it
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=self.STOP_WAIT_S)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            discard(state / "broker.pid")
        self.say("the %s broker did not start; see %s" % (self.title, state / "broker.log"))
        return 1

    def stop(self, name):
        pid = self.broker_pid(name)
        if pid:
            _signal(pid, signal.SIGTERM)
            deadline = time.monotonic() + self.STOP_WAIT_S
            while time.monotonic() < deadline and self.broker_pid(name):
                time.sleep(0.1)
            if self.broker_pid(name):
                _signal(pid, signal.SIGKILL)
        discard(self.state_dir(name) / "broker.pid")
        if self.stop_extra is not None:
            self.stop_extra(name)
        return 0

    def remove(self, name):
        state = self.state_dir(name)
        self.stop(name)
        if not state.exists():
            return 0
        if self.forget and self.configured() is None:
            cmd = [str(self.python()), str(self.broker), "--forget", "--session", name,
                   "--state-dir", str(state)]
            try:
                rc = subprocess.run(cmd, stdin=subprocess.DEVNULL, env=nsight_integrations.host_env(),
                                    timeout=FORGET_WAIT_S).returncode
            except (OSError, subprocess.SubprocessError) as e:
                rc = "%s: %s" % (type(e).__name__, e)
            if rc != 0:
                self.say("what the session keeps on %s was not all removed (%s); the operator "
                         "removes what is named above" % (self.title, rc if isinstance(rc, str)
                                                          else "exit %d" % rc))
        errors = nsight_safefs.remove_tree(state)
        if errors or state.exists():
            self.say("could not remove all of %s (%s); the operator removes it "
                     "(chmod -R u+rwX %s && rm -rf %s)"
                     % (state, "; ".join(errors[:3]) or "it is still there", state, state))
            return 1
        return 0

    def status(self, name):
        """The integration's gate first: an integration the operator unconfigured reads so
        even while a broker it started still runs (stop and remove still stop it)."""
        gate = self.configured()
        if gate is not None:
            print(gate[0])
            if gate[0] == "unavailable" and gate[1]:
                print(gate[1], file=sys.stderr)
            return 0
        print("running" if self.broker_pid(name) else "stopped")
        return 0

    def main(self, argv, doc):
        commands = {"start": (self.start, 2), "stop": (self.stop, 1), "remove": (self.remove, 1),
                    "status": (self.status, 1)}
        if not argv or argv[0] not in commands or len(argv) - 1 != commands[argv[0]][1]:
            print(doc.split("\n\n")[1], file=sys.stderr)
            return 2
        func, _ = commands[argv[0]]
        return func(*argv[1:])


def venv_helper(title, *, credential, error, hostenv, broker, nsight_home):
    """The SessionHelper of an integration whose broker needs the operator's credential file
    (credential.load(nsight_home), raising `error` when the file is broken) and runs under the
    integration's own Python environment (`hostenv`, a nsight_hostenv.HostEnv): configured once
    both are there. The broker binds its socket before it asks its substrate anything
    (start_wait_s), and its close gives a running job up to nsightbrokers.broker.CLOSE_WAIT_S (60 s)
    to write its summary once its remote work is stopped (stop_wait_s is longer); remove has it
    forget what the session keeps on the substrate."""
    name = hostenv.name

    def configured():
        try:
            if credential.load(nsight_home) is None:
                return "not-configured", None
        except error as e:
            return "not-configured", str(e)
        if hostenv.venv_python(nsight_home) is None:
            return "not-configured", ("%s has no %s; the operator runs `nsight configure %s`"
                                      % (hostenv.venv_path(nsight_home), hostenv.sdk, name))
        return None

    return SessionHelper(name, title, "%s jobs" % title,
                         sessions=Path(nsight_home) / name / "sessions", broker=broker,
                         configured=configured,
                         python=lambda: hostenv.venv_python(nsight_home), forget=True,
                         start_wait_s=15, stop_wait_s=75)


def venv_credential(nsight_home, name, *, credential, error, secret):
    """A venv broker's credential (credential.load(nsight_home)) as its launcher starts:
    SystemExit naming the operator's fix when the file is broken (`error`) or there is none."""
    prog = "nsight-%s-broker" % name
    try:
        cred = credential.load(nsight_home)
    except error as e:
        raise SystemExit("%s: %s" % (prog, e))
    if cred is None:
        raise SystemExit("%s: no %s in %s; the operator runs `%s`"
                         % (prog, secret, Path(nsight_home) / "credentials" / name / credential.FILE,
                            credential.FIX))
    return cred


def venv_status(nsight_home, *, credential, error, hostenv, secret, ok):
    """The host/status answer of such an integration, for `nsight configure`: whether its `secret`
    ("token", "key") is saved and its environment imports the SDK, and ok(credential) the
    summary once both are. It reads files only; it never asks the substrate."""
    def say(state, summary, next=""):
        return {"state": state, "summary": summary, "next": next}

    try:
        cred = credential.load(nsight_home)
    except error as e:
        return say("broken", str(e).split("; run", 1)[0], next=credential.FIX)
    if cred is None:
        return say("unset", "no %s saved" % secret, next=credential.FIX)
    if hostenv.venv_python(nsight_home) is None:
        return say("unset", "%s saved, and the integration's Python environment %s has no %s yet"
                   % (secret, hostenv.venv_path(nsight_home), hostenv.sdk), next=credential.FIX)
    return say("ok", ok(cred))
