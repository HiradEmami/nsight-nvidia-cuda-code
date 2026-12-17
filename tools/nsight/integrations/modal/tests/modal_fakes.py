# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A stand-in for the `modal` package, for the Modal transport and broker tests.

`install_fake_modal(test)` puts a stub `modal` (with `modal.exception` and `modal.experimental`)
on sys.modules, removed again when the test ends, and returns the `FakeModal` service behind
it: Sandboxes with a filesystem, exec, snapshots and tags; Images; Volumes; an App. It mirrors
only what the real package does and the transport relies on:
`Sandbox.create(app=, image=, gpu=, cpu=, memory=, timeout=, volumes=, tags=, client=)`,
`sb.exec(*argv, workdir=, timeout=)` returning a process with `.stdout` (readable and
iterable), `.wait()` and `.returncode`, `sb.filesystem.{copy_from_local, copy_to_local}`,
`sb.snapshot_filesystem(timeout=, ttl=)`, `sb.terminate()`, `Sandbox.from_id`,
`Volume.from_name(name, create_if_missing=, client=)`,
`Volume.objects.delete(name, allow_missing=, client=)`, `Image.from_registry(ref).build(app)`,
`Image.from_id`,
`App.lookup(name, create_if_missing=, client=)`, `Client.from_credentials(id, secret).hello()`,
and `modal.experimental.image_delete(id, client=)`.

Two ways to play a Sandbox:

- scripted (the default): its files are a dict (`sandbox.files`) and what a command does is
  `service.exec_handler(sandbox, argv, workdir)`, returning (exit code, output), which may put
  files in `sandbox.files`. `service.hang_exec = "text"` makes every exec whose argv contains
  that text block until its Sandbox is terminated (then exit 137).
- rooted (`install_fake_modal(test, run_root=dir)`): each Sandbox has a real directory,
  `exec` runs the command with real bash there, the absolute paths a job uses (/nsight, /opt,
  /tmp and the Volume mounts) translated into it, a snapshot copies the directory and a new
  Sandbox on it starts from the copy, and a Volume is a directory. What the job runtime does
  then really happens on this host (it needs bash and tar).

Knobs: `service.fail[<name>] = exception` raises it from that call ("Sandbox.create",
"Image.build", "hello", ...); `service.calls` lists every call as (name, kwargs);
`service.build_gate = threading.Event()` holds every `Image.build` until the test sets it.
"""
import itertools
import os
import re
import shutil
import subprocess
import sys
import threading
import types
from pathlib import Path

TOKEN_ID = "ak-0123456789abcdefghij"
TOKEN_SECRET = "as-0123456789abcdefghijklmnop"


class Error(Exception):
    pass


class AuthError(Error):
    pass


class PermissionDeniedError(Error):
    pass


class ResourceExhaustedError(Error):
    pass


class NotFoundError(Error):
    pass


class InvalidError(Error):
    pass


class SandboxFilesystemNotFoundError(Error):
    pass


def ok_handler(sandbox, argv, workdir):
    return 0, ""


class FakeModal:
    def __init__(self, run_root=None):
        self.calls = []
        self.fail = {}
        self.fail_n = {}  # name -> [exception, ...]: raised from that call, one per call
        self.sandboxes = {}
        self.volumes = {}
        self.images = {}
        self.deleted_images = []
        self.exec_handler = rooted_handler if run_root else ok_handler
        self.hang_exec = ""
        self.build_gate = None
        self.create_gate = None  # an Event: Sandbox.create blocks until it is set
        self.expired = set()  # image ids Modal no longer has: Image.from_id raises NotFoundError
        self.run_root = Path(run_root) if run_root else None
        self.path_prefix = ""  # rooted mode: a directory first on the commands' PATH (GNU find)
        self.ids = itertools.count(1)
        self.lock = threading.Lock()

    def hit(self, what, **kwargs):
        with self.lock:
            self.calls.append((what, kwargs))
            queued = self.fail_n.get(what)
            once = queued.pop(0) if queued else None
        if once is not None:
            raise once
        if what in self.fail:
            raise self.fail[what]

    def names(self, name):
        return [kw for n, kw in self.calls if n == name]

    def next_id(self, prefix):
        with self.lock:
            return "%s-%d" % (prefix, next(self.ids))


class FakeClient:
    def __init__(self, service, token_id, token_secret):
        self.service, self.token_id, self.token_secret = service, token_id, token_secret

    def hello(self):
        self.service.hit("hello")


class FakeApp:
    app_id = "ap-1"


class FakeImage:
    def __init__(self, service, tag=None, object_id=None, files=None, directory=None):
        self.service, self.tag, self.object_id = service, tag, object_id
        self.files = dict(files or {})
        self.directory = directory  # rooted mode: the snapshot's files

    def hydrate(self, client=None):
        """The real Image.from_id is lazy and cannot be asked for: an image is only found to be
        gone when something is started on it (Sandbox.create)."""
        self.service.hit("Image.hydrate", id=self.object_id)
        raise InvalidError("Images cannot currently be hydrated on demand; you can build an "
                           "Image by running an App that uses it.")

    def build(self, app=None):
        self.service.hit("Image.build", tag=self.tag)
        if self.service.build_gate is not None:  # a test holds the build until it sets the gate
            self.service.build_gate.wait(30)
        self.object_id = self.service.next_id("im")
        self.service.images[self.object_id] = self
        return self


class FakeVolume:
    def __init__(self, service, name, directory=None):
        self.service, self.name = service, name
        self.files = {}
        self.directory = directory  # rooted mode: the Volume's files
        if directory is not None:
            directory.mkdir(parents=True, exist_ok=True)


class FakeFilesystem:
    def __init__(self, sandbox):
        self.sb = sandbox

    def write_bytes(self, data, path):
        if self.sb.root is None:
            self.sb.files[path] = bytes(data)
            return
        real = self.sb.real(path)
        real.parent.mkdir(parents=True, exist_ok=True)
        real.write_bytes(bytes(data))

    def read_bytes(self, path):
        if self.sb.root is None:
            if path not in self.sb.files:
                raise SandboxFilesystemNotFoundError(path)
            return self.sb.files[path]
        real = self.sb.real(path)
        if not real.is_file():
            raise SandboxFilesystemNotFoundError(path)
        return real.read_bytes()

    def copy_from_local(self, local, remote):
        self.sb.service.hit("Sandbox.copy_from_local", remote=remote)
        self.write_bytes(Path(local).read_bytes(), remote)

    def copy_to_local(self, remote, local):
        self.sb.service.hit("Sandbox.copy_to_local", remote=remote)
        Path(local).write_bytes(self.read_bytes(remote))


class DetachedProcess:
    """What the transport asks of a Sandbox to run a command detached: `bash -c <script>
    nsight-<op> <state dir> ...`, op launch (<workdir> <argv...>), poll, tail (<bytes>) or clean;
    and `nsight-size <path>`, the size of a file. The command runs on a thread of the test
    (through exec_handler, as any command), and poll answers from its record: `rc <code>` once
    it has one, `running` before, `lost` once the record is gone (a test removes it from
    `sandbox.detached`). An exec on a terminated Sandbox is refused, as Modal refuses one."""

    def __init__(self, sandbox, argv):
        self.sb, self.argv = sandbox, argv
        self.op, self.state, self.args = argv[3], argv[4], argv[5:]
        self.returncode, self.stdout = None, self

    def read(self):
        sb, state = self.sb, self.state
        sb.service.hit("Sandbox.exec." + self.op, state=state)
        if sb.terminated.is_set():
            raise NotFoundError("Sandbox %s is not running" % sb.object_id)
        record = sb.detached.get(state)
        if self.op == "launch":
            if record is None:
                record = sb.detached[state] = {"rc": None, "log": ""}
                workdir, inner = self.args[0], list(self.args[1:])

                def go():
                    process = FakeProcess(sb, inner, None if workdir == "." else workdir)
                    process._run()
                    record["log"], record["rc"] = process._out, process.returncode
                threading.Thread(target=go, daemon=True).start()
            sb.service.hit("Sandbox.exec.launch.after", state=state)  # the answer can be lost
            return ""
        if self.op == "poll":
            if record is None:
                return "lost\n"
            return "running\n" if record["rc"] is None else "rc %d\n" % record["rc"]
        if self.op == "size":
            if sb.root is not None:
                real = sb.real(state)
                return "%d\n" % real.stat().st_size if real.is_file() else ""
            return "%d\n" % len(sb.files[state]) if state in sb.files else ""
        if self.op == "tail":
            return (record or {"log": ""})["log"][-int(self.args[0]):]
        sb.detached.pop(state, None)  # clean
        return ""

    def __iter__(self):
        return iter(self.read().splitlines(True))

    def wait(self):
        self.returncode = 0
        return 0


class FakeProcess:
    def __init__(self, sandbox, argv, workdir):
        self.sb, self.argv, self.workdir = sandbox, argv, workdir
        self._out, self.returncode, self._ran = "", None, False
        self.stdout = self

    def _run(self):
        if self._ran:
            return
        self._ran = True
        service = self.sb.service
        if service.hang_exec and service.hang_exec in " ".join(self.argv):
            self.sb.terminated.wait()
            self.returncode, self._out = 137, ""
            return
        self.returncode, self._out = service.exec_handler(self.sb, self.argv, self.workdir)

    def read(self):
        self._run()
        return self._out

    def __iter__(self):
        self._run()
        return iter(self._out.splitlines(True))

    def wait(self):
        self._run()
        return self.returncode


# The absolute paths a job uses, which a rooted Sandbox keeps under its own directory.
_ROOTED = ("/nsight", "/opt", "/tmp")


class FakeSandbox:
    def __init__(self, service, kwargs):
        self.service = service
        self.object_id = service.next_id("sb")
        self.kwargs = kwargs
        self.tags = dict(kwargs.get("tags") or {})
        self.volumes = kwargs.get("volumes") or {}
        self.files = {}
        self.detached = {}  # state dir -> {"rc", "log"} of a command run detached
        self.execs = []
        self.terminated = threading.Event()
        self.filesystem = FakeFilesystem(self)
        self.root = None
        if service.run_root is not None:
            self.root = service.run_root / self.object_id
            image = kwargs.get("image")
            if image is not None and image.directory is not None:
                shutil.copytree(image.directory, self.root, symlinks=True)
            else:
                self.root.mkdir(parents=True)

    # -- a rooted Sandbox's paths ---------------------------------------------------------

    def real(self, path):
        """The real path of a Sandbox path: under a mounted Volume's directory, or the root."""
        path = str(path)
        for mount, volume in sorted(self.volumes.items(), key=lambda kv: -len(kv[0])):
            if path == mount or path.startswith(mount + "/"):
                return volume.directory / path[len(mount):].lstrip("/")
        return self.root / path.lstrip("/")

    def translate(self, text):
        """`text` with every Sandbox path in it (mounts, /nsight, /opt, /tmp) made real, in one
        pass so a replacement is not itself rescanned."""
        mounts = {m: str(v.directory) for m, v in self.volumes.items()
                  if getattr(v, "directory", None) is not None}
        prefixes = sorted(mounts, key=len, reverse=True) + list(_ROOTED)
        pattern = re.compile(r"(?<![A-Za-z0-9_.~$-])(%s)(?=/|$|[^A-Za-z0-9_.-])" %
                             "|".join(re.escape(p) for p in prefixes))
        return pattern.sub(lambda m: mounts.get(m.group(1), str(self.root) + m.group(1)), text)

    def exec(self, *argv, workdir=None, timeout=None, **kw):
        self.service.hit("Sandbox.exec", argv=argv, workdir=workdir, timeout=timeout)
        self.execs.append(argv)
        if (len(argv) > 4 and argv[:2] == ("bash", "-c")
                and argv[3] in ("nsight-launch", "nsight-poll", "nsight-tail", "nsight-clean", "nsight-size")):
            argv = argv[:3] + (argv[3][len("nsight-"):],) + argv[4:]
            return DetachedProcess(self, argv)
        return FakeProcess(self, argv, workdir)

    def snapshot_filesystem(self, timeout=55, ttl=None):
        self.service.hit("Sandbox.snapshot_filesystem", timeout=timeout, ttl=ttl)
        image_id = self.service.next_id("im")
        directory = None
        if self.root is not None:
            directory = self.service.run_root / "images" / image_id
            shutil.copytree(self.root, directory, symlinks=True)
        image = FakeImage(self.service, object_id=image_id, files=self.files, directory=directory)
        image.ttl = ttl
        self.service.images[image_id] = image
        return image

    def poll(self):
        """None while the Sandbox runs, else its exit code."""
        return 137 if self.terminated.is_set() else None

    def terminate(self, wait=False):
        self.service.hit("Sandbox.terminate", id=self.object_id)
        self.terminated.set()


def rooted_handler(sandbox, argv, workdir):
    """Run the command with real bash in the Sandbox's directory (see the module docstring)."""
    env = dict(os.environ,
               PATH=os.pathsep.join(filter(None, [sandbox.service.path_prefix,
                                                  os.environ.get("PATH", "")])),
               COPYFILE_DISABLE="1",  # macOS tar: no AppleDouble `._x` members, as GNU tar has none
               NSIGHT_RT_SPEC=str(sandbox.root / "nsight" / "spec"),
               NSIGHT_RT_BUILDS=str(sandbox.root / "nsight" / "builds"),
               NSIGHT_RT_BUILD_OUT=str(sandbox.root / "nsight" / "build-out"),
               NSIGHT_RT_RUNTIME=str(sandbox.root / "opt" / "nsight-runtime"),
               NSIGHT_RT_CACHE=str(sandbox.root / "tmp" / ".nsight-cache"),
               NSIGHT_RT_CCACHE_BIN=str(sandbox.root / "tmp" / "nsight-ccache-bin"))
    cwd = sandbox.real(workdir) if workdir else sandbox.root
    cwd.mkdir(parents=True, exist_ok=True)
    # A script the command runs by name (`bash runtime/compile`) holds absolute paths of its own.
    root = str(sandbox.root)
    for word in re.findall(r"[A-Za-z0-9_./-]+", " ".join(argv)):
        script = cwd / word
        if script.is_file() and script.stat().st_size < (1 << 20):
            text = script.read_text(errors="surrogateescape")
            if root not in text:  # translated once
                script.write_text(sandbox.translate(text), errors="surrogateescape")
    done = subprocess.run([sandbox.translate(a) for a in argv], cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=300)
    return done.returncode, done.stdout + done.stderr


def install_fake_modal(test, run_root=None):
    """Put the stub `modal` on sys.modules for the length of `test`; return its service. With
    `run_root` (a directory) the Sandboxes are rooted there and run commands for real."""
    service = FakeModal(run_root)
    mod = types.ModuleType("modal")
    exc = types.ModuleType("modal.exception")
    for cls in (Error, AuthError, PermissionDeniedError, ResourceExhaustedError, NotFoundError,
                InvalidError, SandboxFilesystemNotFoundError):
        setattr(exc, cls.__name__, cls)
    exc.ConnectionError = type("ConnectionError", (Error,), {})
    mod.exception = exc
    mod.stream_type = types.SimpleNamespace(StreamType=types.SimpleNamespace(
        STDOUT="STDOUT", PIPE="PIPE", DEVNULL="DEVNULL"))

    class Client:
        @staticmethod
        def from_credentials(token_id, token_secret):
            service.hit("Client.from_credentials", token_id=token_id, token_secret=token_secret)
            return FakeClient(service, token_id, token_secret)

    class App:
        @staticmethod
        def lookup(name, client=None, create_if_missing=False, environment_name=None):
            service.hit("App.lookup", name=name, create=create_if_missing)
            return FakeApp()

    class Image:
        @staticmethod
        def from_registry(tag, secret=None, **kw):
            service.hit("Image.from_registry", tag=tag)
            return FakeImage(service, tag=tag)

        @staticmethod
        def from_id(image_id, client=None):
            service.hit("Image.from_id", id=image_id)  # lazy: expiry shows at hydrate or use
            return service.images.get(image_id) or FakeImage(service, object_id=image_id)

    class VolumeObjects:
        @staticmethod
        def delete(name, allow_missing=False, environment_name=None, client=None):
            service.hit("Volume.objects.delete", name=name)
            if name not in service.volumes:
                if allow_missing:
                    return
                raise NotFoundError("Volume %r not found" % name)
            del service.volumes[name]

    class Volume:
        objects = VolumeObjects()

        @staticmethod
        def from_name(name, create_if_missing=False, client=None, **kw):
            service.hit("Volume.from_name", name=name, create=create_if_missing)
            if name not in service.volumes:
                directory = service.run_root / "volumes" / name if service.run_root else None
                service.volumes[name] = FakeVolume(service, name, directory=directory)
            return service.volumes[name]

    class Sandbox:
        @staticmethod
        def create(*args, **kwargs):
            service.hit("Sandbox.create", **kwargs)
            if service.create_gate is not None:  # Modal is slow to find a GPU: held until opened
                service.create_gate.wait(60)
            image = kwargs.get("image")
            if image is not None and image.object_id in service.expired:
                raise NotFoundError("Image %s not found" % image.object_id)
            sb = FakeSandbox(service, kwargs)
            service.sandboxes[sb.object_id] = sb
            return sb

        @staticmethod
        def from_id(sandbox_id, client=None):
            service.hit("Sandbox.from_id", id=sandbox_id)
            return service.sandboxes[sandbox_id]

    experimental = types.ModuleType("modal.experimental")

    def image_delete(image_id, client=None):
        service.hit("image_delete", id=image_id)
        service.deleted_images.append(image_id)
        image = service.images.pop(image_id, None)
        if image is not None and image.directory is not None:
            shutil.rmtree(image.directory, ignore_errors=True)
    experimental.image_delete = image_delete
    mod.experimental = experimental
    mod.Client, mod.App, mod.Image, mod.Volume, mod.Sandbox = Client, App, Image, Volume, Sandbox
    mod.__version__ = "1.6.4-fake"
    saved = {k: sys.modules.get(k) for k in ("modal", "modal.exception", "modal.experimental")}
    sys.modules.update({"modal": mod, "modal.exception": exc, "modal.experimental": experimental})

    def restore():
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
    test.addCleanup(restore)
    return service
