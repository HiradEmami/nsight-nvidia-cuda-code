# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The socket server the host-side brokers share (each integration's broker).

A broker listens on a unix socket inside the session clone, takes one JSON request line
per connection and answers one JSON line. This module holds that generic server; what a
broker does with a request is its own, and a job request is checked in request.py.
"""
import errno
import json
import os
import signal
import socketserver
import stat
import sys
import threading
import time
from pathlib import Path

import nsight_jobs

from .wire import BIND_DIR_ENV, MAX_REQUEST_BYTES, BadRequest, OverBudget

# Connections served at once; one more is answered "busy" and closed at once, so an agent
# opening connections it never uses cannot exhaust the broker's threads or descriptors.
MAX_HANDLERS = 64
# How long accepting waits after a failure such as running out of descriptors (EMFILE):
# the listening socket stays readable, and retrying at once would spin a CPU.
ACCEPT_BACKOFF_S = 0.1


class Handler(socketserver.StreamRequestHandler):
    # socketserver applies it to the connection: a client that sends no request line within
    # it is answered with an error and closed. A `wait` blocks on its job after the line was
    # read, so it is not limited by this.
    timeout = 30

    def handle(self):
        try:
            line = self.rfile.readline(MAX_REQUEST_BYTES + 1)
        except OSError:  # socket.timeout included
            self.answer({"ok": False, "error": "no request within %s s; the broker closed the "
                                               "connection" % self.timeout})
            return
        try:
            if not line.endswith(b"\n"):
                raise BadRequest("request must be one JSON line under %d bytes"
                                 % MAX_REQUEST_BYTES)
            try:
                request = json.loads(line.decode())
            except ValueError:
                raise BadRequest("request is not JSON")
            if not isinstance(request, dict):
                raise BadRequest("request is not an object")
            response = self.server.broker.handle(request)
        except OverBudget as e:
            response = {"ok": False, "error": str(e), "code": nsight_jobs.OVER_BUDGET}
        except BadRequest as e:
            response = {"ok": False, "error": str(e)}
        except Exception as e:  # every request gets an answer, whatever went wrong
            response = {"ok": False, "error": "the broker failed: %s: %s" % (type(e).__name__, e)}
        self.answer(response)

    def answer(self, response):
        try:
            self.wfile.write(json.dumps(response, sort_keys=True).encode() + b"\n")
            self.wfile.flush()
        except OSError:
            pass  # the client went away; the job, if any, keeps running


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    # The listen backlog. On Linux a connect to a unix socket whose backlog is full fails at
    # once with EAGAIN when the client has a timeout (nsight-run sets one), so a burst of
    # connections beyond it reads as a broker that is not answering.
    request_queue_size = MAX_HANDLERS

    def get_request(self):
        try:
            return super().get_request()
        except OSError as e:
            # Out of descriptors or memory: serve_forever would retry at once, and forever.
            if e.errno in (errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM):
                time.sleep(ACCEPT_BACKOFF_S)
            raise

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                request.settimeout(1)
                request.sendall(json.dumps(
                    {"ok": False, "error": "the broker is busy (%d connections open); try "
                                           "again" % MAX_HANDLERS}).encode() + b"\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()  # no thread started to release it
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def bind(socket_path, broker, prog):
    """A Server on `socket_path` (mode 0600) answering through broker.handle(request)."""
    path = Path(socket_path)
    bind = os.environ.get(BIND_DIR_ENV)
    if bind:
        path = Path(bind) / path.name
    if path.parent.is_symlink():  # the agent's .nsight: never a directory it names
        raise SystemExit("%s: %s is a symlink" % (prog, path.parent))
    path.parent.mkdir(mode=0o700 if bind else 0o777, parents=True, exist_ok=True)
    # Everything below happens in the directory opened now without following a symlink
    # (O_NOFOLLOW): the agent swapping .nsight for a link after the check above redirects
    # nothing. The socket is bound by its name from inside that directory (fchdir; the
    # broker is still single-threaded here).
    try:
        dfd = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as e:
        raise SystemExit("%s: %s: %s" % (prog, path.parent, e.strerror))
    cwd = os.open(".", os.O_RDONLY | os.O_DIRECTORY)
    old = os.umask(0o177)
    try:
        try:
            st = os.stat(path.name, dir_fd=dfd, follow_symlinks=False)
        except FileNotFoundError:
            st = None
        if st is not None and not stat.S_ISSOCK(st.st_mode):
            raise SystemExit("%s: %s exists and is not a socket" % (prog, path))
        if st is not None:
            os.unlink(path.name, dir_fd=dfd)  # left by a broker that did not shut down cleanly
        os.fchdir(dfd)
        server = Server(path.name, Handler)
        server.server_address = str(path)
        server.socket_dir_fd, server.socket_name = os.dup(dfd), path.name
    finally:
        os.fchdir(cwd)
        os.umask(old)
        os.close(cwd)
        os.close(dfd)
    server.broker = broker
    server.slots = threading.BoundedSemaphore(MAX_HANDLERS)
    return server


def serve(broker, socket_path, prog, *, note=None, first_offer=False, on_close=()):
    """Serve `broker` (a nsightbrokers.broker.Broker, or anything with its session,
    settle_in_background, handle and close) on `socket_path` until SIGTERM or ^C, then close
    it: a job dies with the broker, so none is left running with no one to collect it.
    note(text) writes the broker's log line (default: stderr, after `prog`). With first_offer the
    substrate's offer is fetched in the background as the broker starts, so no agent's request
    waits on the first answer. on_close: what is closed after the broker (its transport).
    Returns the exit status, 0."""
    note = note or (lambda text: print("%s: %s" % (prog, text), file=sys.stderr, flush=True))
    server = bind(socket_path, broker, prog)
    broker.settle_in_background()
    note("serving %s on %s" % (broker.session, server.server_address))
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
    if first_offer:
        def fetch():
            try:
                broker.substrate.offer()
            except BadRequest as e:
                note(str(e))
        threading.Thread(target=fetch, daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        broker.close()
        for close in on_close:
            close()
        server.server_close()
        remove_socket(server)
    return 0


def remove_socket(server):
    """Remove the server's socket at shutdown from the directory bind opened, never by path,
    and only if it is still a socket."""
    dfd = getattr(server, "socket_dir_fd", None)
    if dfd is None:
        return
    try:
        st = os.stat(server.socket_name, dir_fd=dfd, follow_symlinks=False)
        if stat.S_ISSOCK(st.st_mode):
            os.unlink(server.socket_name, dir_fd=dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)
        server.socket_dir_fd = None
