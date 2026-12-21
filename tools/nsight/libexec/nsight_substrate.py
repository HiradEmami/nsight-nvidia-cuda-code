# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""What `nsight-run` knows of a substrate: one client of a session broker, the same for every kind.

A substrate is a place `nsight-run` sends jobs, through a session broker on a socket in the clone.
The wire is the same for all of them (describe, pin, submit, wait), and no substrate has code
in the agent:

  call(path, request, timeout)     one request, one answer; Refused / Unreachable /
                                   OverBudget
  socket_path(root, rel)           where a session broker's socket is, seen from the agent
  BrokerClient                     a session's client of one broker
  kinds(roots=None)                the installed substrates' kinds
  client_for(root, kind)           the client of one kind (Refused when it is not installed)
"""
import json
import os
import socket
from pathlib import Path

import nsight_integrations
import nsight_jobs

# How long a broker request may take, under an agent's two-minute command limit: a broker
# answers from what it has, so no request waits on a remote login.
BROKER_TIMEOUT_S = 100


class Refused(Exception):
    pass


class Unreachable(Refused):
    """No answer from a broker: it refused the connection, or closed it without a reply."""


class OverBudget(Refused):
    """The broker declined a job because what the substrate spent has reached its cost budget
    (code over_budget); the message says what was spent and the budget."""


def call(path, request, timeout):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(path)
        sock.sendall(json.dumps(request).encode() + b"\n")
        data = b""
        while not data.endswith(b"\n"):
            chunk = sock.recv(1 << 16)
            if not chunk:
                break
            data += chunk
    except OSError as e:
        raise Unreachable("cannot reach the broker at %s: %s" % (path, e))
    finally:
        sock.close()
    try:
        response = json.loads(data.decode())
    except ValueError:
        raise Unreachable("the broker sent an unreadable response")
    if not response.get("ok"):
        error = response.get("error", "request refused")
        if response.get("code") == nsight_jobs.OVER_BUDGET:
            raise OverBudget(error)
        raise Refused(error)
    return response


def socket_path(root, rel):
    """The socket <root>/<rel> of a session broker; where podman runs in a VM the host's sockets
    are forwarded into a directory mounted into the container, which NSIGHT_BROKER_SOCKET_DIR names
    (see libexec/nsight-socket-forward), and the socket is the one of that name there."""
    forwarded = os.environ.get("NSIGHT_BROKER_SOCKET_DIR")
    return str(Path(forwarded) / Path(rel).name) if forwarded else str(Path(root) / rel)


def session_name(root):
    """The session's name from its host record, or a placeholder."""
    try:
        return json.loads((Path(root) / ".nsight" / "host.json").read_text()).get("name") or "<name>"  # nsight-lint: ok the agent's read-only view of the name, for messages
    except (OSError, ValueError):
        return "<name>"


class BrokerClient:
    """A client of one session broker, on its socket in the clone. One request per connection.
    What it knows of the substrate beyond the wire is the broker's own describe (see the module)."""

    def __init__(self, root, kind, socket_rel, state, absent=None):
        """`state` is the broker's directory under $NSIGHT_HOME (its log is named in a message);
        `absent` says why there may be no broker."""
        self.root, self.kind, self.state = root, kind, state
        self.path = socket_path(root, socket_rel)
        self.absent = absent

    # -- the wire ops ---------------------------------------------------------------

    def call(self, request, timeout=BROKER_TIMEOUT_S, job_id=None):
        name = session_name(self.root)
        look = "the broker's log, $NSIGHT_HOME/%s/%s/broker.log" % (self.state, name)
        if not os.path.exists(self.path):
            raise Refused("no %s broker for this session: %s, or the broker is not running; the "
                          "operator can check %s"
                          % (self.kind, self.absent or "%s is not set up on this host" % self.kind,
                             look))
        try:
            return call(self.path, request, timeout=timeout)
        except Unreachable as e:
            kept = ("" if job_id is None else
                    " A job's result is kept: once it runs again, `nsight-run wait %s` reports it "
                    "(a restarted broker finishes an unfinished job as an infrastructure "
                    "failure, it never leaves one hanging)." % job_id)
            raise Refused("the session's %s broker is not answering (it may have stopped); the "
                          "operator can check %s.%s (%s)" % (self.kind, look, kept, e))

    def describe(self):
        return self.call({"op": "describe"})

    def pin(self, gpu):
        """The broker's answer to a pin: the GPU and the environment made runnable on it (state
        "preparing" first, where it takes a while)."""
        return self.call({"op": "pin", "gpu": gpu})

    def submit(self, request):
        return self.call(dict(request, op="submit"))["id"]

    def poll(self, job_id, timeout):
        """(state, summary, submitted, detail): the job's state, its summary once finished,
        when the broker took it (seconds since the epoch) and why it has not started yet (or
        None)."""
        response = self.call({"op": "wait", "id": job_id, "timeout_s": timeout},
                             timeout=timeout + 30, job_id=job_id)
        return (response["state"], response.get("summary"), response.get("submitted"),
                response.get("detail"))


def _scan(roots):
    roots = roots if roots is not None else nsight_integrations.default_roots(
        Path(__file__).resolve().parent)
    return nsight_integrations.discover(roots, side="agent")


def kinds(roots=None):
    """The substrate kinds a session can use: the installed integrations', by name."""
    return [s.kind for s in _scan(roots).substrates()]


def client_for(root, kind, roots=None):
    """The client of the installed substrate of this kind, for the session whose clone is ROOT.
    Refused when no such kind is installed."""
    item = _scan(roots).integration_for(kind)
    if item is None:
        raise Refused("the substrate kind %s is not installed in this agent image; the "
                      "installed kinds are: %s" % (kind, ", ".join(kinds(roots)) or "none"))
    command = item.configure.command if item.configure else None
    absent = ("%s is not set up on this host (the operator runs `nsight configure %s`)" % (kind, command)
              if command else "%s is not available on this host" % kind)
    return BrokerClient(root, kind, nsight_integrations.broker_socket(item.name), item.broker.state,
                        absent=absent)
