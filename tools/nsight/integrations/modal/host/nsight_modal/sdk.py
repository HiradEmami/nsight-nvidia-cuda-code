# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Modal transport: the one module of the integration that imports `modal`.

The substrate (substrate.py) asks it for what a pin and a job need, each carried out in a
Modal Sandbox with no network:

  build_environment(reference)       the job environment image, built on Modal: its id
  add_tools(image, bundle, tags, stop)
                                     the image with the tools bundle unpacked in it (Ran.image)
  compile(image, source, command, ...)
                                     a CPU Sandbox builds the job's trees; when the command
                                     exits 0 its filesystem is kept as an image (Ran.image)
  run(image, gpu, command, ...)      a GPU Sandbox runs the job; the result file is copied back
                                     when it is not larger than the caller takes
  cancel(sandbox)                    True once the Sandbox is gone
  delete_image(image), delete_volume(name), close()

Each Sandbox call answers a Ran: what its one Sandbox did, how long it lived (billed_s: from
created to terminated, what Modal bills) and whether it could not be terminated (stuck: it bills
until its own timeout). A call that fails raises a ModalError whose `ran` says the same once the
Sandbox existed. ImageGone (Modal has no such image), NeverStarted (Modal did not start the
Sandbox within CREATE_WAIT_S) and Stopped (the caller's stop() came first) are ModalErrors. Every
ModalError's text has the operator's token scrubbed from it (Modal's own messages can echo what
was sent); `status` is the HTTP-like status of the cause, when there is one (401, 403, 404, 429).

A command runs detached in its Sandbox and the transport asks after it, so a lost connection (a
laptop asleep, no network) does not end a job: the client is made again, the Sandbox is found
again by its id, and only the command's own time limit (by the wall clock) ends the wait.

The client is made from the token pair alone (modal.Client.from_credentials): the process
environment and ~/.modal.toml are never consulted.
"""
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import nsight_jobs

# GPU -> list price in USD per second (modal.com/pricing). The names are lowercase, as every
# kind names its GPUs (nsightbrokers.validate.GPU_RE); Modal spells them in capitals.
GPUS = {"t4": 0.000164, "l4": 0.000222, "a10": 0.000306, "l40s": 0.000542,
        "a100-40gb": 0.000583, "a100-80gb": 0.000694, "h100": 0.001097, "h200": 0.001261,
        "b200": 0.001736}
# The CUDA architecture (compute capability, without the dot) of each GPU, which the builds
# target (NSIGHT_CUDA_ARCH).
CUDA_ARCH = {"t4": "75", "l4": "89", "a10": "86", "l40s": "89", "a100-40gb": "80",
             "a100-80gb": "80", "h100": "90", "h200": "90", "b200": "100"}
# The CPU the builds target (NSIGHT_CPU_ARCH): a build runs on a CPU Sandbox whose processor is not
# the GPU host's, so it is generic; every Modal GPU host has AVX2.
CPU_ARCH = "x86-64-v3"
# A Sandbox's GPU is billed at this multiple of the list price (non-preemptible rates). The CPU
# and memory rates are Sandbox rates already: USD per core-second and per GiB-second.
SANDBOX_MULTIPLIER = 3
SANDBOX_CPU_USD_PER_S = 0.00003942
SANDBOX_MEM_USD_PER_GIB_S = 0.00000667
MAX_TIME_MIN = 1440  # a Sandbox lives at most 24 hours
MAX_SANDBOX_S = 86400
# What a Sandbox's lifetime allows beyond its phase's own limit (copying files in, starting).
SANDBOX_SLACK_S = 300

# Where a Sandbox's files are.
SOURCE_DIR = "/nsight/src"
SOURCE_TAR = "/nsight/source.tgz"
CACHE_MOUNT = "/nsight-cache"
# The tools bundle is unpacked into the environment image (add_tools): a Volume would not do,
# as an upload keeps a symlink to a file as a copy of the file and skips a symlink to a
# directory, and the bundle is made of symlinks.
TOOLS_DIR = nsight_jobs.TOOLS_PATH
TOOLS_TAR = "/nsight/tools.tgz"
# The ncu that goes over the bundle's (add_tools): a Sandbox cannot lock the GPU's clocks.
NCU_SHIM = Path(__file__).resolve().parent / "ncu-shim"
TOOLS_CPUS, TOOLS_MEM_MB = 2, 8192
TOOLS_WAIT_S = 1800

# A snapshot is kept this long; Modal expires it after.
SNAPSHOT_TTL_S = 7 * 24 * 3600
# A snapshot of a big build takes longer than the SDK's 55 s default.
SNAPSHOT_TIMEOUT_S = 600
POLL_S = 0.2
# A Sandbox that will not stop keeps billing until its own timeout: terminate is tried this many
# times, BACKOFF_S (growing) apart, before the Sandbox is reported stuck.
TERMINATE_TRIES = 3
TERMINATE_BACKOFF_S = 0.5
# A command runs detached in its Sandbox (DETACH_LAUNCH): it outlives the connection that
# started it, and the transport asks after it. Its state is DRIVE_STATE, a directory of Nsight AI Agent's
# outside the job's /tmp: `pid`, `log` and, once the command ended, `rc`. While the connection
# is down the asking is tried again, DETACH_POLL_S growing to DETACH_POLL_MAX_S apart, and
# OUTAGE_PAUSE_S growing to OUTAGE_PAUSE_MAX_S between tries after a failure; only the command's
# own time limit ends the wait.
DRIVE_STATE = "/nsight/drive"
DETACH_POLL_S = 1.0
DETACH_POLL_MAX_S = 10.0
OUTAGE_PAUSE_S = 2.0
OUTAGE_PAUSE_MAX_S = 30.0
# How much of a command's output is read once it ends.
DETACH_TAIL_BYTES = 256 << 10
# `bash -c SCRIPT nsight-<op> <state dir> ...`. launch: <workdir> <argv...>; it makes the state
# directory first, so a launch sent again (its answer was lost) finds the command running and
# starts nothing. poll answers `rc <code>` once the command ended, `running` while its process
# lives (or has not yet written its pid), and `lost` when the state is gone or the process
# died without an rc: the job removed it, or the Sandbox lost it.
DETACH_LAUNCH = r'''state=$1; workdir=$2; shift 2
mkdir -p "${state%/*}" && mkdir "$state" 2>/dev/null || { [ -d "$state" ] && exit 0; exit 98; }
export NSIGHT_STATE="$state" NSIGHT_WORKDIR="$workdir"
( nohup bash -c 'echo $$ > "$NSIGHT_STATE/pid"
( cd "$NSIGHT_WORKDIR" && "$@" ) > "$NSIGHT_STATE/log" 2>&1 </dev/null
echo $? > "$NSIGHT_STATE/rc.tmp"; mv "$NSIGHT_STATE/rc.tmp" "$NSIGHT_STATE/rc"' nsight-job "$@" \
  >/dev/null 2>&1 </dev/null & )
'''
DETACH_POLL = r'''s=$1
if [ -f "$s/rc" ]; then echo "rc $(cat "$s/rc")"; exit 0; fi
if [ ! -d "$s" ]; then echo lost; exit 0; fi
if [ ! -f "$s/pid" ] || kill -0 "$(cat "$s/pid")" 2>/dev/null; then echo running; exit 0; fi
if [ -f "$s/rc" ]; then echo "rc $(cat "$s/rc")"; else echo lost; fi
'''
DETACH_TAIL = 'tail -c "$2" "$1/log" 2>/dev/null; exit 0'
DETACH_CLEAN = 'rm -rf "$1"; exit 0'
# The size of the result file, nothing when there is none.
RESULT_SIZE = '[ -f "$1" ] && wc -c < "$1"; exit 0'
# How long to wait for Modal to start a Sandbox (it can take minutes to find a GPU: 12 s to over
# 500 s on an L4 in the live runs). An hour: a job waits for its GPU rather than failing and
# being run again.
CREATE_WAIT_S = float(os.environ.get("NSIGHT_MODAL_CREATE_WAIT_S", 3600))
STOPPING = "the broker is stopping; the job was cancelled"

_STATUS = {"AuthError": 401, "PermissionDeniedError": 403, "NotFoundError": 404,
           "ResourceExhaustedError": 429}
# Failures of the connection itself, by class name (the SDK's own and grpc's): after one the
# client is made again, since a client that lost its connection can stay unusable.
_CONNECTION_FAILURES = {"ConnectionError", "ClientClosed", "ServiceError", "StreamTerminatedError",
                        "OSError"}


class ModalError(Exception):
    def __init__(self, message, status=None, transient=False):
        super().__init__(message)
        self.status = status
        self.transient = transient  # the connection failed: asking again can work
        self.ran = None  # the Sandbox's Ran, once there was one


class ImageGone(ModalError):
    """Modal has no such image: a snapshot expires after its TTL, and an image cannot be asked
    for (Modal does not hydrate one on demand), so this is found when a Sandbox is started on
    it."""


class NeverStarted(ModalError):
    """Modal did not start the Sandbox within CREATE_WAIT_S."""


class Stopped(ModalError):
    """The caller's stop() came first."""


class GaveUp(ModalError):
    """The command's time ran out while the connection to Modal was down."""


@dataclass
class Ran:
    """What one Sandbox did. rc is the command's exit status, or None when it was cut short:
    `cut` says why ("time_limit", "stopped", or "lost": its state in the Sandbox is gone). log
    is the end of its output; image the snapshot it was kept as; result_bytes the size of the
    result it left (None: none), copied back when has_result. phases: seconds spent waiting for
    the Sandbox (create_s), copying in, running and copying out."""
    sandbox: str
    rc: object = None
    cut: object = None
    log: str = ""
    image: object = None
    result_bytes: object = None
    has_result: bool = False
    billed_s: float = 0.0
    stuck: bool = False
    phases: dict = field(default_factory=dict)


class _Live:
    """A Sandbox's current handle: after a lost connection it is found again by its id."""

    def __init__(self, sandbox):
        self.sandbox = sandbox


def _status_of(exc):
    for cls in type(exc).__mro__:
        if cls.__name__ in _STATUS:
            return _STATUS[cls.__name__]
    return None


def _connection_failed(exc):
    return any(cls.__name__ in _CONNECTION_FAILURES for cls in type(exc).__mro__)


def _scrub(text, secrets):
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    return text


def _import_modal():
    try:
        import modal
    except ImportError:
        raise ModalError("the `modal` package is not installed in this interpreter; the "
                         "operator runs `nsight configure modal`") from None
    return modal


def verify(token_id, token_secret):
    """Ask Modal whether it accepts the pair; the workspace's name, when Modal says one (the
    SDK does not, so it is empty). ModalError (401 for a refused pair) when it does not."""
    modal = _import_modal()
    try:
        modal.Client.from_credentials(token_id, token_secret).hello()
    except Exception as e:
        raise ModalError("Modal did not accept the token: %s" % _scrub(
            str(e) or type(e).__name__, (token_id, token_secret)), _status_of(e)) from None
    return ""


def _deadline(stop, until, late):
    """A wait's give_up: Stopped once stop() is true, GaveUp(late) once the wall clock passes
    `until` (a sleeping laptop does not stop Modal's clock), else None."""
    def give_up():
        if stop and stop():
            return Stopped(STOPPING)
        if time.time() >= until:
            return GaveUp(late)
        return None
    return give_up


class ModalSdk:
    """Nothing is asked of Modal until a call needs it: the client and the app are made on the
    first call, and again on the first call after the connection failed."""

    def __init__(self, token_id, token_secret, app_name="nsight-modal"):
        self._modal = _import_modal()
        self._secrets = (token_id, token_secret)
        self._app_name = app_name
        self._conn = None  # (client, app) once connected
        self._conn_lock = threading.Lock()

    def _connection(self):
        with self._conn_lock:
            if self._conn is None:
                token_id, token_secret = self._secrets
                client = self._call("connect to Modal", lambda: self._modal.Client.from_credentials(
                    token_id, token_secret), connecting=True)
                app = self._call("find the Modal app", lambda: self._modal.App.lookup(
                    self._app_name, client=client, create_if_missing=True), connecting=True)
                self._conn = (client, app)
            return self._conn

    @property
    def _client(self):
        return self._connection()[0]

    @property
    def _app(self):
        return self._connection()[1]

    def _drop_connection(self):
        with self._conn_lock:
            conn, self._conn = self._conn, None
        close = getattr(conn[0], "close", None) if conn else None
        if close:
            try:
                close()
            except Exception:
                pass

    def _call(self, what, fn, connecting=False):
        """fn(), with any failure as a ModalError that says what was being done. A failure of
        the connection drops the client, so the next call makes a new one."""
        try:
            return fn()
        except ModalError:
            raise
        except Exception as e:
            if not connecting and _connection_failed(e):
                self._drop_connection()
            raise ModalError("%s: %s" % (what, _scrub(str(e) or type(e).__name__, self._secrets)),
                             _status_of(e), transient=_connection_failed(e)) from None

    def close(self):
        self._drop_connection()

    # -- images -------------------------------------------------------------------------

    def build_environment(self, reference):
        """The job environment image `reference` (a registry image), built on Modal: its id.
        It can take minutes the first time Modal pulls it."""
        return self._call("build the job environment %s" % reference, lambda: (
            self._modal.Image.from_registry(reference).build(self._app).object_id))

    def delete_image(self, image_id):
        self._call("delete the image %s" % image_id,
                   lambda: self._modal.experimental.image_delete(image_id, client=self._client))

    def delete_volume(self, name):
        """Delete the named Volume; one already gone is not an error."""
        self._call("delete the Volume %s" % name,
                   lambda: self._modal.Volume.objects.delete(name, allow_missing=True,
                                                            client=self._client))

    def _image(self, image_id):
        return self._modal.Image.from_id(image_id, client=self._client)

    # -- Sandboxes ----------------------------------------------------------------------

    def _create(self, what, stop, **kw):
        """Start a Sandbox. Modal can take minutes to (a GPU, the image): the wait is bounded by
        CREATE_WAIT_S and ends when `stop()` turns true; a Sandbox that Modal starts after the
        caller gave up is terminated at once, as nobody would be tracking it. Every Sandbox has
        no network: what it runs is the agent's (a build, a job), and everything it needs comes
        in and goes out through Modal's API (copies, the cache Volume)."""
        kw["timeout"] = min(kw["timeout"], MAX_SANDBOX_S)
        kw["block_network"] = True
        box, done, lock = {}, threading.Event(), threading.Lock()

        def start():
            try:
                found = self._call(what, lambda: self._modal.Sandbox.create(
                    app=self._app, client=self._client, **kw))
            except BaseException as e:  # raised to the caller, in its own thread
                found, box["err"] = None, e
            with lock:
                box["sandbox"] = found
                late = box.get("abandoned")
                done.set()
            if late and found is not None:
                self._terminate(found)
        threading.Thread(target=start, daemon=True, name="modal-create").start()
        deadline = time.monotonic() + CREATE_WAIT_S
        while not done.wait(POLL_S):
            gave_up = None
            if stop and stop():
                gave_up = Stopped("%s: %s" % (what, STOPPING))
            elif time.monotonic() >= deadline:
                gave_up = NeverStarted("%s: Modal did not start a Sandbox within %d s (a GPU may "
                                       "not be free)" % (what, CREATE_WAIT_S))
            if gave_up:
                with lock:
                    if not done.is_set():
                        box["abandoned"] = True
                        raise gave_up
                break  # it arrived just now: it is used
        err = box.get("err")
        if err is not None:
            if isinstance(err, ModalError) and err.status == 404:
                raise ImageGone(str(err), 404) from None  # Modal does not have the image
            raise err
        return box["sandbox"]

    def _sandboxed(self, what, stop, started, body, **create):
        """Start a Sandbox, tell `started(its id)`, run body(live, ran) and terminate it; the
        Ran, with the seconds it lived and whether it would not stop, also on any error raised
        (as its `ran`). When `started` raises, the Sandbox is terminated and the error raised."""
        asked = time.monotonic()
        sandbox = self._create(what, stop, **create)
        ran = Ran(sandbox=sandbox.object_id)
        ran.phases["create_s"] = round(time.monotonic() - asked, 1)
        live, born = _Live(sandbox), time.time()
        try:
            if started is not None:
                started(sandbox.object_id)
            body(live, ran)
            return ran
        except Exception as e:
            e.ran = ran
            raise
        finally:
            ran.stuck = not self._terminate(live.sandbox)
            ran.billed_s = time.time() - born  # what it costs: rounded only where shown

    def _terminate(self, sandbox):
        """Stop the Sandbox, trying again when Modal fails to (a lost connection: with the
        Sandbox found again by its id); one Modal says is gone is stopped. False when it would
        not stop."""
        handle = sandbox
        for attempt in range(1, TERMINATE_TRIES + 1):
            try:
                handle.terminate()
                return True
            except Exception as e:
                if _status_of(e) == 404:
                    return True
                if attempt < TERMINATE_TRIES:
                    time.sleep(TERMINATE_BACKOFF_S * attempt)
                    if _connection_failed(e):
                        self._drop_connection()
                        try:
                            handle = self._modal.Sandbox.from_id(sandbox.object_id,
                                                                 client=self._client)
                        except Exception:
                            pass
        return False

    def cancel(self, sandbox_id):
        """Terminate the Sandbox `sandbox_id`: True once it is gone (one Modal no longer has
        is); a ModalError when Modal could not be asked."""
        try:
            self._call("cancel the Sandbox %s" % sandbox_id, lambda: self._modal.Sandbox.from_id(
                sandbox_id, client=self._client).terminate())
        except ModalError as e:
            if e.status == 404:
                return True
            raise
        return True

    def _exec_checked(self, sandbox, what, *argv):
        def go():
            proc = sandbox.exec(*argv)
            out = proc.stdout.read()
            proc.wait()
            if proc.returncode != 0:
                raise ModalError("%s failed (exit %s): %s" % (what, proc.returncode,
                                                              (out or "")[-300:].strip()))
        self._call(what, go)

    def _copy_in(self, sandbox, local, remote):
        """Copy a local file to `remote`, making its directory first (a file copied into a
        directory that is not there fails)."""
        parent = str(PurePosixPath(remote).parent)
        self._exec_checked(sandbox, "make %s" % parent, "mkdir", "-p", parent)
        self._call("copy %s in" % Path(local).name,
                   lambda: sandbox.filesystem.copy_from_local(str(local), remote))

    # -- a command that outlives the connection ------------------------------------------

    @staticmethod
    def _nap(seconds, give_up):
        """Wait `seconds`; give_up()'s error, if it comes sooner."""
        end = time.monotonic() + seconds
        while True:
            gave_up = give_up()
            left = end - time.monotonic()
            if gave_up or left <= 0:
                return gave_up
            time.sleep(min(POLL_S, left))

    def _persist(self, live, what, fn, give_up):
        """fn(the Sandbox), waiting out a lost connection: the client is made again and the
        Sandbox found again by its id (the old handle is bound to the old client), until it
        answers or give_up() has an error (raised). A failure that is not the connection's (the
        Sandbox is gone, Modal refuses) is a ModalError at once."""
        pause = OUTAGE_PAUSE_S
        while True:
            try:
                return self._call(what, lambda: fn(live.sandbox))
            except ModalError as e:
                if not e.transient:
                    raise
                last = e
            while True:
                gave_up = self._nap(pause, give_up)
                if gave_up:
                    raise type(gave_up)("%s: %s (the connection to Modal was lost: %s)"
                                        % (what, gave_up, last))
                pause = min(pause * 2, OUTAGE_PAUSE_MAX_S)
                try:
                    live.sandbox = self._call("find the Sandbox again", lambda: (
                        self._modal.Sandbox.from_id(live.sandbox.object_id, client=self._client)))
                    break
                except ModalError as e:
                    if not e.transient:
                        raise
                    last = e

    @staticmethod
    def _script(sandbox, script, op, *args):
        proc = sandbox.exec("bash", "-c", script, "nsight-" + op, *args)
        out = proc.stdout.read()
        proc.wait()
        return proc.returncode, out or ""

    def _launch(self, sandbox, argv, workdir):
        rc, out = self._script(sandbox, DETACH_LAUNCH, "launch", DRIVE_STATE, workdir or ".",
                               *argv)
        if rc != 0:
            raise ModalError("the command did not start (exit %s): %s" % (rc, out[-300:].strip()))

    def _poll(self, sandbox):
        """The command's exit status, "running" or "lost" (DETACH_POLL)."""
        _, out = self._script(sandbox, DETACH_POLL, "poll", DRIVE_STATE)
        answer = out.strip()
        if answer.startswith("rc "):
            try:
                return int(answer[3:])
            except ValueError:
                raise ModalError("the command's exit status is not a number: %r"
                                 % answer[:80]) from None
        if answer in ("running", "lost"):
            return answer
        raise ModalError("the command's state is not one the transport knows: %r" % answer[:80])

    def _tail(self, sandbox):
        return self._script(sandbox, DETACH_TAIL, "tail", DRIVE_STATE, str(DETACH_TAIL_BYTES))[1]

    def _drive(self, live, argv, workdir, wall_s, stop):
        """Run `argv` in the Sandbox detached: (exit code, None, the end of its output), or
        (None, why it was cut short, what it said so far): "time_limit" once `wall_s` seconds
        of the wall clock passed, "stopped" once `stop()` is true (the Sandbox is then
        terminated), "lost" when its state in the Sandbox is gone. A lost connection is waited
        out; `live.sandbox` is the Sandbox's current handle."""
        deadline = time.time() + wall_s
        give_up = _deadline(stop, deadline, "the command did not finish within %d s" % wall_s)
        try:
            self._persist(live, "start the command",
                          lambda sb: self._launch(sb, argv, workdir), give_up)
            interval = DETACH_POLL_S
            while True:
                state = self._persist(live, "ask after the command", self._poll, give_up)
                if state == "lost":
                    return None, "lost", self._call("read the command's output",
                                                    lambda: self._tail(live.sandbox))
                if state != "running":
                    break
                gave_up = self._nap(interval, give_up)
                if gave_up:
                    raise gave_up
                interval = min(interval * 1.5, DETACH_POLL_MAX_S)
        except (Stopped, GaveUp) as e:
            self._terminate(live.sandbox)
            try:  # what it said so far, if Modal answers now
                out = self._call("read the command's output", lambda: self._tail(live.sandbox))
            except ModalError:
                out = ""
            return None, "stopped" if isinstance(e, Stopped) else "time_limit", out
        out = self._persist(live, "read the command's output", self._tail,
                            _deadline(stop, deadline + SANDBOX_SLACK_S, "the Sandbox's time is up"))
        return state, None, out

    def _keep(self, live, give_up):
        """The Sandbox's filesystem, without the command's state, kept as an image: its id."""
        self._persist(live, "clean up the command's state", lambda sb: self._script(
            sb, DETACH_CLEAN, "clean", DRIVE_STATE), give_up)
        return self._persist(live, "keep the filesystem as an image",
                             lambda sb: sb.snapshot_filesystem(
                                 timeout=SNAPSHOT_TIMEOUT_S, ttl=SNAPSHOT_TTL_S), give_up).object_id

    # -- what a pin and a job ask for ---------------------------------------------------

    def add_tools(self, image_id, bundle_tar, tags, stop=None):
        """The image `image_id` with the tools bundle (a gzip tar of the directory the runtime
        puts first on PATH) unpacked at TOOLS_DIR (Ran.image): a CPU Sandbox copies the tar in
        and unpacks it with tar, which keeps the bundle's symlinks, the ncu shim goes over the
        bundle's ncu, and its filesystem is kept as an image. `stop()` turning true ends it.
        Nothing else is judged: an environment that lacks what a job needs fails that job's
        command with its own message."""
        def body(live, ran):
            sandbox = live.sandbox
            self._copy_in(sandbox, bundle_tar, TOOLS_TAR)
            self._exec_checked(sandbox, "make the tools directory", "mkdir", "-p", TOOLS_DIR)
            ran.rc, ran.cut, ran.log = self._drive(live, ["tar", "-xzf", TOOLS_TAR, "-C",
                                                          TOOLS_DIR], None, TOOLS_WAIT_S, stop)
            if ran.cut == "stopped":
                raise Stopped("unpacking the tools bundle: %s" % STOPPING)
            if ran.rc != 0:
                raise ModalError("the tools bundle did not unpack (%s): %s" % (
                    "exit %s" % ran.rc if ran.rc is not None else ran.cut,
                    " | ".join(ran.log.splitlines()[-10:])))
            self._install_ncu_shim(live.sandbox)
            ran.image = self._keep(live, _deadline(stop, time.time() + TOOLS_WAIT_S,
                                                   "the Sandbox's time is up"))
        return self._sandboxed("start the tools Sandbox", stop, None, body,
                               image=self._image(image_id), cpu=TOOLS_CPUS, memory=TOOLS_MEM_MB,
                               tags=tags, timeout=TOOLS_WAIT_S + SANDBOX_SLACK_S)

    def _install_ncu_shim(self, sandbox):
        """The bundle's bin/ncu becomes bin/ncu-real (a symlink to its launcher, which stays
        where it is) and the shim takes its name."""
        ncu = TOOLS_DIR + "/bin/ncu"
        self._exec_checked(sandbox, "install the ncu shim (move the bundle's ncu)",
                           "mv", ncu, ncu + "-real")
        self._call("install the ncu shim", lambda: sandbox.filesystem.copy_from_local(
            str(NCU_SHIM), ncu))
        self._exec_checked(sandbox, "install the ncu shim (make it executable)",
                           "chmod", "755", ncu)

    def compile(self, image_id, source_tar, command, cpus, mem_mb, tags, cache_volume, wall_s,
                started=None, stop=None):
        """Build in a CPU Sandbox on `image_id`: `source_tar` is unpacked into SOURCE_DIR and
        `command` run there (its stderr joins its output), with `cache_volume` mounted at
        CACHE_MOUNT. When it exits 0 the Sandbox's filesystem is kept as an image (Ran.image).
        `started(sandbox id)` is told once the Sandbox exists, and `stop()` turning true ends
        the build."""
        def body(live, ran):
            sandbox = live.sandbox
            self._copy_in(sandbox, source_tar, SOURCE_TAR)
            self._exec_checked(sandbox, "make %s" % SOURCE_DIR, "mkdir", "-p", SOURCE_DIR)
            self._exec_checked(sandbox, "unpack the sources", "tar", "-xzf", SOURCE_TAR,
                               "-C", SOURCE_DIR)
            until = time.time() + wall_s + SANDBOX_SLACK_S
            ran.rc, ran.cut, ran.log = self._drive(live, ["bash", "-c", "%s 2>&1" % command],
                                                   SOURCE_DIR, wall_s, stop)
            if ran.rc == 0:
                ran.image = self._keep(live, _deadline(stop, until, "the Sandbox's time is up"))
        return self._sandboxed(
            "start the build Sandbox", stop, started, body, image=self._image(image_id),
            cpu=cpus, memory=mem_mb, tags=tags, timeout=wall_s + SANDBOX_SLACK_S,
            volumes={CACHE_MOUNT: self._modal.Volume.from_name(
                cache_volume, create_if_missing=True, client=self._client)})

    def run(self, image_id, gpu, command, inputs, result_path, result_dest, max_result_bytes,
            cpus, mem_mb, tags, wall_s, started=None, stop=None):
        """Run `command` (bash -c) in a GPU Sandbox on `image_id`, each (local file, path) of
        `inputs` copied in first. The file the command leaves at `result_path` is measured
        (Ran.result_bytes) and, when it holds at most `max_result_bytes`, copied to
        `result_dest` (Ran.has_result). A command not done in `wall_s` seconds (the Sandbox
        lives longer, so this deadline, not Modal's, ends an overrun), or running when
        `stop()` turns true, is cut short. `started(sandbox id)` is told once the Sandbox
        exists."""
        def body(live, ran):
            copying = time.monotonic()
            for local, remote in inputs:
                self._copy_in(live.sandbox, local, remote)
            ran.phases["copy_in_s"] = round(time.monotonic() - copying, 1)
            running = time.time()
            ran.rc, ran.cut, ran.log = self._drive(live, ["bash", "-c", command], None, wall_s,
                                                   stop)
            ran.phases["run_s"] = round(time.time() - running, 1)
            if ran.cut:
                return
            give_up = _deadline(stop, running + wall_s + SANDBOX_SLACK_S,
                                "the Sandbox's time is up")
            size = self._persist(live, "measure the result", lambda sb: self._script(
                sb, RESULT_SIZE, "size", result_path)[1].strip(), give_up)
            if not size:
                return  # the command left no result
            try:
                ran.result_bytes = int(size)
            except ValueError:
                raise ModalError("the result's size is not a number: %r" % size[:80]) from None
            if ran.result_bytes > max_result_bytes:
                return
            fetching = time.monotonic()
            self._persist(live, "copy the result out", lambda sb: sb.filesystem.copy_to_local(
                result_path, str(result_dest)), give_up)
            ran.has_result = True
            ran.phases["copy_out_s"] = round(time.monotonic() - fetching, 1)
        return self._sandboxed(
            "start the GPU Sandbox", stop, started, body, image=self._image(image_id),
            gpu=gpu.upper(), cpu=cpus, memory=mem_mb, tags=tags, timeout=wall_s + SANDBOX_SLACK_S)
