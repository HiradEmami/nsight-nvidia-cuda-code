# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""What many test modules share: fakes of the programs and servers the code under test talks to,
and the ways a test reaches code that is not an importable module."""
import json
import os
import re
import selectors
import subprocess
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def bash_functions(*names):
    """The bash source of bin/nsight's functions NAMES, each from `name() {` to its closing `}`."""
    text = (REPO / "bin" / "nsight").read_text()
    out = []
    for name in names:
        m = re.search(r"(?ms)^%s\(\) \{\n.*?^\}\n" % re.escape(name), text)
        if not m:
            raise AssertionError("bin/nsight has no function %s" % name)
        out.append(m.group(0))
    return "\n".join(out)


def fake_programs(bin_dir, **scripts):
    """BIN_DIR/NAME, an executable holding TEXT, for each NAME=TEXT: stand-ins on a test's PATH."""
    bin_dir = Path(bin_dir)
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name, text in scripts.items():
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)


# A fake clock for the job runtime: `date +%s` (and +%s.%N) reads the seconds in $FAKE_CLOCK;
# `timeout -k K LEFT CMD...` appends LEFT to $FAKE_CLOCK.calls and runs CMD, which moves the
# clock by writing the file, and exits 124 with the clock at the deadline when CMD left it past
# the deadline, else with CMD's status.
FAKE_DATE = """#!/bin/bash
case "$1" in
    +%s) cat "$FAKE_CLOCK" ;;
    +%s.%N) echo "$(cat "$FAKE_CLOCK").000000000" ;;
    *) exec /bin/date "$@" ;;
esac
"""
FAKE_TIMEOUT = """#!/bin/bash
echo "$3" >> "$FAKE_CLOCK.calls"
left=$3; shift 3
start=$(cat "$FAKE_CLOCK")
"$@"; rc=$?
if [ "$(cat "$FAKE_CLOCK")" -gt $((start + left)) ]; then
    echo $((start + left)) > "$FAKE_CLOCK"; exit 124
fi
exit $rc
"""


def fake_clock(bin_dir, clock, now=1000):
    """The fake `date` and `timeout` in BIN_DIR, their clock the file CLOCK, set to NOW."""
    fake_programs(bin_dir, date=FAKE_DATE, timeout=FAKE_TIMEOUT)
    Path(clock).write_text("%d\n" % now)


def logging_podman(body=""):
    """A fake podman's script: it appends each call's arguments as one line to $PODMAN_LOG, runs
    BODY (sh), and exits 0."""
    return '#!/bin/sh\nprintf \'%s\\n\' "$*" >> "$PODMAN_LOG"\n' + body + "exit 0\n"


# `ps -q` lists the agent named in $RUNNING; `image exists` finds the images in $IMAGES.
LISTING_PODMAN = logging_podman("""case "$1 $2" in
    "ps -q") case "$*" in *"^nsight-$RUNNING-agent\\$"*) [ -n "$RUNNING" ] && echo c0ffee ;; esac ;;
    "image exists") case " $IMAGES " in *" $3 "*) exit 0 ;; esac; exit 1 ;;
esac
""")


def event(role, outcome, **fields):
    """An event of .nsight/events.jsonl in the shape the hooks' writers make: a fresh id, a time and
    no summary lines unless FIELDS give them."""
    return {"id": uuid.uuid4().hex[:8], "ts": "2026-01-01T00:00:00Z", "role": role,
            "outcome": outcome, "summary": [], **fields}


def git(cwd, *args):
    """git ARGS run in CWD, raising if it fails; its stdout."""
    return subprocess.run(["git", *map(str, args)], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout


def load_script(path, name):
    """The Python program at PATH (a script with no .py extension, say), run as a fresh module
    named NAME that is not entered in sys.modules."""
    loader = SourceFileLoader(name, str(path))
    module = module_from_spec(spec_from_loader(name, loader))
    loader.exec_module(module)
    return module


class Backlogged(ThreadingHTTPServer):
    """A stand-in server that queues a burst of connections, as the proxy does (the default
    backlog, 5, can overflow under a test's concurrent requests), and whose shutdown() wakes
    serve_forever at once rather than at its next poll."""
    request_queue_size = 64

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._stopping = False
        self._wake_r, self._wake_w = os.pipe()
        self._served = threading.Event()
        self._served.set()

    def serve_forever(self, poll_interval=None):
        self._served.clear()
        try:
            with selectors.DefaultSelector() as sel:
                sel.register(self, selectors.EVENT_READ)
                sel.register(self._wake_r, selectors.EVENT_READ)
                while not self._stopping:
                    if any(key.fileobj is self for key, _ in sel.select()):
                        self._handle_request_noblock()
                    self.service_actions()
        finally:
            self._served.set()

    def shutdown(self):
        if not self._stopping:
            self._stopping = True
            os.write(self._wake_w, b"\0")
        self._served.wait()

    def server_close(self):
        super().server_close()
        for fd in (self._wake_r, self._wake_w):
            try:
                os.close(fd)
            except OSError:
                pass
        self._wake_r = self._wake_w = -1


def json_reply(h, status, obj, headers=()):
    """Answer the request handler H is serving with STATUS and OBJ as a JSON body."""
    b = json.dumps(obj).encode()
    h.send_response(status)
    h.send_header("content-type", "application/json")
    for k, v in headers:
        h.send_header(k, v)
    h.send_header("content-length", str(len(b)))
    h.end_headers()
    h.wfile.write(b)


def ok(h):
    json_reply(h, 200, {"ok": True})


class Upstream:
    """A fake HTTP server on loopback: records each request in `requests` (method, path, headers
    by lower-case name, body) and answers it with `respond(handler)`, `ok` unless one is given."""

    def __init__(self, respond=ok):
        self.requests = []
        self.respond = respond
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def handle_any(self):
                n = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(n) if n else b""
                outer.requests.append({"method": self.command, "path": self.path,
                                       "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
                outer.respond(self)

            do_GET = do_POST = do_PUT = do_DELETE = handle_any

        self.server = Backlogged(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def installed_libexec(parent):
    """<parent>/libexec as `make install` lays it out, for a test that runs bin/nsight: symlinks to
    the repository's libexec/ and, beside them, the session config tool and its schema module
    from agent/hooks/."""
    libexec = Path(parent) / "libexec"
    libexec.mkdir()
    for f in (REPO / "libexec").iterdir():
        (libexec / f.name).symlink_to(f)
    for name in ("nsight-session-config", "_nsight_session_config.py"):
        (libexec / name).symlink_to(REPO / "agent" / "hooks" / name)
    return libexec


# Presets for a made-up gateway, written under NSIGHT_HOME/presets/ so a test does not depend on
# whichever providers the installed integrations add.
PRESETS = {
    "claude": """name = "gateway"
upstream = "https://gateway.example.com"
credentials = ["api-key"]
key_header = "x-api-key"

[env]
CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS = "1"

[models]
opus = "vendor/claude-opus"
sonnet = "vendor/claude-sonnet"
haiku = "vendor/claude-haiku"
""",
    "codex": """name = "gateway"
upstream = "https://gateway.example.com"
path = "/v1"
credentials = ["api-key"]
model = "vendor/model-1"
""",
}


def write_test_presets(nsight_home):
    """The `gateway` preset for each agent, as the operator's own presets."""
    for agent, text in PRESETS.items():
        d = Path(nsight_home) / "presets" / agent
        d.mkdir(parents=True, exist_ok=True)
        (d / "gateway.toml").write_text(text)


def configure_provider(nsight_home, agents=("claude", "codex"), preset="gateway"):
    """Write a selection and a private credential for each agent under NSIGHT_HOME."""
    nsight_home = Path(nsight_home)
    write_test_presets(nsight_home)
    (nsight_home / "provider").mkdir(parents=True, exist_ok=True)
    for agent in agents:
        (nsight_home / "provider" / (agent + ".toml")).write_text(
            'preset = "%s"\ncredential = "api-key"\n' % preset)
        d = nsight_home / "credentials" / agent
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        secret = d / "secret"
        secret.write_text("test-key-0123456789\n")
        secret.chmod(0o600)
