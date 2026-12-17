# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The registry of integrations.

An integration is a directory `<root>/<name>/` holding an `integration.toml` and the files it
names, under `host/` for the host side. The core never lists integrations: it scans the roots
(the installed `$LIBEXEC/integrations/`, or the source tree's `integrations/` before an install,
plus any `$NSIGHT_INTEGRATIONS` roots) and uses what it finds, so a tree without an integration's
directory simply does not have it.

  name = "demo"                     # the directory's name
  description = "what it is for"

  [host]
  session = "host/session"          # start|stop|remove|status NAME [CLONE], run with the pod
  proxy = "host/proxy"              # `proxy NSIGHT_HOME`: prints the JSON of what this integration
                                    #   adds to the session's credential proxy (see nsight-provider)
  share_dirs = ["demo"]             # directories of the clone's .nsight/ that `nsight session share` takes
  check_gpu = "host/check-gpu"      # `check-gpu GPU`: refuse (exit 1, a message) a GPU the
                                    #   substrate does not offer, when a session is made for it

  [configure]
  command = "demo"                  # `nsight configure demo`
  handler = "host/configure"
  flags = ["--host"]                # offered by completion
  configured = "credentials/demo/demo.json"   # under $NSIGHT_HOME, in credentials/demo/ or demo/:
                                    #   present once it is set up

  [broker]                          # a host process per session, on .nsight/<name>.sock in the
                                    #   session's clone (broker_socket)
  state = "demo/sessions"           # under $NSIGHT_HOME: the broker's per-session state
  share = "records"                 # "records" (the default: broker.log, pin.json, audit.jsonl
                                    #   and jobs/*.json|log) or "whole": what `nsight session
                                    #   share` takes of that state
  share_files = ["pending.json"]    # files of the state beside the records that share takes

  [substrate]                       # a place `nsight-run` sends jobs, through the broker
  kind = "demo"                     # substrate.kind in .nsight/session.yaml
  hint = "one line for the agent"   # what the substrate is, in the agent's startup context
  detects_gpu = false               # true: the GPU is whatever the host has, so a session spec
                                    #   need not name one (the default: it must)

  [contributes]                     # files for another integration's or the core's extension point:
  "notify.presets" = "host/presets" #   a directory, under a dotted point name that point defines
                                    #   (notify.presets: more mail servers for nsight configure notify)

  [status]                          # how `nsight configure` shows whether this is set up
  run = "host/status"               # `status`: prints one JSON object, {"state": "ok" | "unset" |
                                    #   "broken" | "unavailable", "summary": "one line",
                                    #   "next": "the command to run"}. It looks at files and
                                    #   local facts; it does not ask the service

  [meter]                           # the cost this integration has a cap for: --cost-budget
                                    #   <meter>=<usd>, or `nsight session config <name> set
                                    #   limits.cost_usd.<meter> <usd>`
  name = "demo"                     # the meter's name (default: the integration's name);
                                    #   not `inference`, the core's meter (nor is it an
                                    #   integration's name)
  essential = true                  # true (the default): the loop pauses while the budget is reached;
                                    #   false: the meter does not pause the loop

  [agent]
  session_view = "agent/session_view.py"   # what `nsight-summary` and `nsight session rm` ask it about
                                    #   the session's work (external_spend, live_work); it runs
                                    #   on the host and in the agent image, so it lives here

The host installs `integration.toml` and `host/`, the agent image `integration.toml` and `agent/`;
`discover(roots, side)` checks the files of the side it is asked for ("host" or "agent"; "names"
checks none, for a caller that needs only what is installed, on either side).

Every part but the name and description is optional. A descriptor that is wrong is reported in
`Found.problems` and skipped; the rest are used. Stdlib only.
"""
import importlib.util
import os
import re
import shutil
import stat
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

NAME_RE = re.compile(r"[a-z][a-z0-9-]{1,31}")
# The core's own meter (the session's model traffic): no integration takes the name.
RESERVED = ("inference",)
KIND_RE = re.compile(r"[a-z][a-z0-9]{1,15}")
STATE_RE = re.compile(r"[a-z][a-z0-9_-]*(/[a-z][a-z0-9_-]*)*")
# What the core owns: no integration may take these.
RESERVED_COMMANDS = frozenset({"claude", "codex", "help"})

_TOP = {"name", "description", "host", "configure", "broker", "substrate", "agent",
        "contributes", "status", "meter"}
POINT_RE = re.compile(r"[a-z][a-z0-9]*(\.[a-z][a-z0-9-]*)+")
HINT_MAX = 200
SHARE_DIR_RE = re.compile(r"[a-z][a-z0-9-]{0,31}")
SHARE_FILE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)*")
FLAG_RE = re.compile(r"--[a-z][a-z0-9-]*")
SHARES = ("records", "whole")
_PARTS = {"host": {"session", "check_gpu", "proxy", "share_dirs"},
          "configure": {"command", "handler", "flags", "configured"},
          "broker": {"state", "share", "share_files"}, "substrate": {"kind", "hint", "detects_gpu"},
          "agent": {"session_view"}, "status": {"run"},
          "meter": {"name", "essential"}}


@dataclass(frozen=True)
class Configure:
    command: str
    handler: Path
    flags: tuple = ()
    configured: str = ""  # a file under $NSIGHT_HOME that exists once the integration is set up


def broker_socket(name):
    """The socket of integration NAME's broker, relative to the session's clone."""
    return ".nsight/%s.sock" % name


@dataclass(frozen=True)
class Broker:
    state: str
    share: str = "records"
    share_files: tuple = ()


@dataclass(frozen=True)
class Substrate:
    """A substrate; its broker is the integration's `broker`."""
    kind: str
    hint: str = ""
    detects_gpu: bool = False


@dataclass(frozen=True)
class Meter:
    """The cost meter an integration declares; its name is the key of the operator's cap."""
    name: str
    essential: bool = True


@dataclass(frozen=True)
class Integration:
    name: str
    description: str
    path: Path
    session: Path = None
    configure: Configure = None
    substrate: Substrate = None
    check_gpu: Path = None
    broker: Broker = None
    contributes: tuple = ()  # ((point, directory), ...)
    proxy: Path = None
    session_view: Path = None
    share_dirs: tuple = ()
    status: Path = None
    meter: Meter = None


@dataclass
class Found:
    integrations: list = field(default_factory=list)
    problems: list = field(default_factory=list)

    def substrates(self):
        return [i.substrate for i in self.integrations if i.substrate]

    def meters(self):
        """The cost meters the integrations declare, in integration name order."""
        return [i.meter for i in self.integrations if i.meter]

    def integration_for(self, kind):
        """The integration whose substrate has this kind, or None."""
        return next((i for i in self.integrations
                     if i.substrate and i.substrate.kind == kind), None)

    def substrate_for(self, kind):
        return next((s for s in self.substrates() if s.kind == kind), None)

    def contributions(self, point):
        """The directories integrations give the extension point `point`, in integration
        name order."""
        return [d for i in self.integrations for p, d in i.contributes if p == point]

    def proxies(self):
        """The integrations that add to the credential proxy."""
        return [i for i in self.integrations if i.proxy]

    def session_views(self):
        """[(name, file)] of the integrations that can describe the session's work (side host or agent)."""
        return [(i.name, i.session_view) for i in self.integrations if i.session_view]

    def share_dirs(self):
        """The directories of a clone's .nsight/ integrations ask `nsight session share` to take."""
        out = []
        for i in self.integrations:
            out += [d for d in i.share_dirs if d not in out]
        return out

    def brokers(self):
        """[(integration name, Broker)] of every integration that has one."""
        return [(i.name, i.broker) for i in self.integrations if i.broker]

    def configure_commands(self):
        return [i.configure.command for i in self.integrations if i.configure]

    def check_gpu_for(self, kind):
        """The check-gpu handler of the integration with this substrate kind, or None."""
        item = self.integration_for(kind)
        return item.check_gpu if item else None

    def configure_flags(self, command):
        return next((i.configure.flags for i in self.integrations
                     if i.configure and i.configure.command == command), ())

    def configure_handler(self, command):
        return next((i.configure.handler for i in self.integrations
                     if i.configure and i.configure.command == command), None)


class _Bad(Exception):
    pass


def host_env(env=None):
    """The environment an integration's host program runs in (its session helper, broker,
    configure handler, status, proxy hook): `env` (os.environ) with the core's modules, this
    libexec, first on PYTHONPATH, which is how those programs import them."""
    env = dict(os.environ if env is None else env)
    here = str(Path(__file__).resolve().parent)
    env["PYTHONPATH"] = here + (":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


def default_roots(libexec, env=None):
    """The roots to scan: the installed integrations beside `libexec`, else the source tree's
    (libexec's parent), then those $NSIGHT_INTEGRATIONS names (colon separated)."""
    env = os.environ if env is None else env
    libexec = Path(libexec)
    installed = libexec / "integrations"
    roots = [installed if installed.is_dir() else libexec.parent / "integrations"]
    roots += [Path(p) for p in env.get("NSIGHT_INTEGRATIONS", "").split(":") if p]
    return roots


def _inside(rel, what):
    """`rel` names a path inside the integration (checked by name only)."""
    if not isinstance(rel, str) or not rel or os.path.isabs(rel) or ".." in Path(rel).parts:
        raise _Bad("%s must name a file inside the integration, got %r" % (what, rel))


def _table(data, key):
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise _Bad("%s must be a table" % key)
    unknown = set(value) - _PARTS[key]
    if unknown:
        raise _Bad("unknown keys in [%s]: %s" % (key, ", ".join(sorted(unknown))))
    return value


def _string(table, key, what):
    value = table.get(key)
    if not isinstance(value, str) or not value:
        raise _Bad("%s needs %s" % (what, key))
    return value


def _file(base, rel, what, executable=True):
    """The path `rel` names inside `base`: an existing file (executable unless it is
    imported) whose real path is inside `base` too."""
    _inside(rel, what)
    path = base / rel
    if not path.is_file():
        raise _Bad("%s file %s does not exist" % (what, rel))
    try:
        path.resolve().relative_to(base.resolve())
    except ValueError:
        raise _Bad("%s file %s must be inside the integration" % (what, rel)) from None
    if executable and not os.access(path, os.X_OK):
        raise _Bad("%s file %s is not executable" % (what, rel))
    return path


def _load(directory, side):
    name = directory.name
    host = side == "host"
    if not NAME_RE.fullmatch(name):
        raise _Bad("the directory name is not a valid integration name")
    if name in RESERVED:
        raise _Bad("the name %r is reserved for the core's meter" % name)
    try:
        data = tomllib.loads((directory / "integration.toml").read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise _Bad("integration.toml is not valid TOML: %s" % e) from None
    unknown = set(data) - _TOP
    if unknown:
        raise _Bad("unknown keys: %s" % ", ".join(sorted(unknown)))
    if data.get("name") != name:
        raise _Bad("name %r must equal the directory name %s" % (data.get("name"), name))
    description = data.get("description")
    if not isinstance(description, str) or not description.strip():
        raise _Bad("a description is required")
    session = configure = substrate = None
    host_table = _table(data, "host")
    check_gpu = None
    if host_table and "session" in host_table:
        session = _file(directory, host_table["session"], "session") if host else None
        if not host:
            _inside(host_table["session"], "session")
    proxy = None
    if host_table and "proxy" in host_table:
        proxy = _file(directory, host_table["proxy"], "proxy") if host else None
        if not host:
            _inside(host_table["proxy"], "proxy")
    share_dirs = host_table.get("share_dirs", []) if host_table else []
    if (not isinstance(share_dirs, list) or len(set(share_dirs)) != len(share_dirs)
            or not all(isinstance(d, str) and SHARE_DIR_RE.fullmatch(d) for d in share_dirs)):
        raise _Bad("share_dirs must be a list of distinct plain directory names")
    if host_table and "check_gpu" in host_table:
        check_gpu = _file(directory, host_table["check_gpu"], "check_gpu") if host else None
        if not host:
            _inside(host_table["check_gpu"], "check_gpu")
    table = _table(data, "configure")
    if table is not None:
        command = _string(table, "command", "[configure]")
        if not NAME_RE.fullmatch(command):
            raise _Bad("the configure command %r is not a plain word" % command)
        if command in RESERVED_COMMANDS:
            raise _Bad("the configure command %s is reserved" % command)
        flags = table.get("flags", [])
        if (not isinstance(flags, list) or len(set(flags)) != len(flags)
                or not all(isinstance(f, str) and FLAG_RE.fullmatch(f) for f in flags)):
            raise _Bad("configure flags must be a list of distinct long options (--name)")
        handler = table.get("handler")
        if host:
            handler = _file(directory, handler, "configure handler")
        else:
            _inside(handler, "configure handler")
            handler = None
        configured = table.get("configured", "")
        if configured and not (isinstance(configured, str) and re.fullmatch(
                r"(credentials/)?%s/[A-Za-z0-9_][A-Za-z0-9._-]*" % re.escape(name), configured)):
            raise _Bad("configured must be credentials/%s/<file> or %s/<file>, got %r"
                       % (name, name, configured))
        configure = Configure(command, handler, tuple(flags), configured)
    broker = substrate = None
    table = _table(data, "broker")
    if table is not None:
        state = _string(table, "state", "[broker]")
        if not STATE_RE.fullmatch(state):
            raise _Bad("the state directory %r must be a relative path of plain words" % state)
        share = table.get("share", "records")
        if share not in SHARES:
            raise _Bad("the broker share must be one of: %s" % ", ".join(SHARES))
        files = table.get("share_files", [])
        if (not isinstance(files, list) or len(set(files)) != len(files) or len(files) > 16
                or not all(isinstance(f, str) and len(f) <= 64 and SHARE_FILE_RE.fullmatch(f)
                           for f in files)):
            raise _Bad("share_files must be a list of distinct plain file names")
        broker = Broker(state, share, tuple(files))
    table = _table(data, "substrate")
    if table is not None:
        kind = _string(table, "kind", "[substrate]")
        if broker is None:
            raise _Bad("a substrate needs a [broker] to send its jobs through")
        if not KIND_RE.fullmatch(kind):
            raise _Bad("the substrate kind %r is not a plain lower-case word" % kind)
        hint = table.get("hint", "")
        if not isinstance(hint, str) or len(hint) > HINT_MAX or (
                "hint" in table and not hint.strip()):
            raise _Bad("the substrate hint must be a line of at most %d characters" % HINT_MAX)
        detects = table.get("detects_gpu", False)
        if not isinstance(detects, bool):
            raise _Bad("substrate detects_gpu must be true or false")
        substrate = Substrate(kind, hint.strip(), detects)
    status = None
    table = _table(data, "status")
    if table is not None:
        rel = _string(table, "run", "[status]")
        if host:
            status = _file(directory, rel, "status")
        else:
            _inside(rel, "status")
    session_view = None
    table = _table(data, "agent")
    if table and "session_view" in table:
        rel = table["session_view"]
        if not isinstance(rel, str) or not rel.endswith(".py"):
            raise _Bad("the session_view must be a .py file inside the integration")
        if side in ("host", "agent"):  # installed on both: the host reads it, so does the image
            session_view = _file(directory, rel, "session_view", executable=False)
        else:
            _inside(rel, "session_view")
    meter = None
    table = _table(data, "meter")
    if table is not None:
        meter_name = table.get("name", name)
        if not isinstance(meter_name, str) or not NAME_RE.fullmatch(meter_name):
            raise _Bad("the meter name %r must be a lower-case word of 2 to 32 characters"
                       % (meter_name,))
        if meter_name in RESERVED:
            raise _Bad("the meter name %r is reserved for the core's meter of the session's "
                       "model traffic" % meter_name)
        essential = table.get("essential", True)
        if not isinstance(essential, bool):
            raise _Bad("meter essential must be true or false")
        meter = Meter(meter_name, essential)
    contributes = []
    table = data.get("contributes")
    if table is not None:
        if not isinstance(table, dict):
            raise _Bad("contributes must be a table")
        for point, rel in table.items():
            if not POINT_RE.fullmatch(point):
                raise _Bad("the extension point %r is not a dotted name" % point)
            _inside(rel, "contributes %s" % point)
            path = directory / rel
            if host and not path.is_dir():
                raise _Bad("contributes %s: %s is not a directory" % (point, rel))
            if host:
                try:
                    path.resolve().relative_to(directory.resolve())
                except ValueError:
                    raise _Bad("contributes %s: %s must be inside the integration"
                               % (point, rel)) from None
            contributes.append((point, path))
    return Integration(name, description.strip(), directory, session, configure, substrate,
                       check_gpu, broker, tuple(contributes), proxy, session_view, tuple(share_dirs),
                       status, meter)


def discover(roots, side="host"):
    """Scan `roots` (directories of integrations, in precedence order) and return the
    integrations found, by name, and what was wrong with the ones that were skipped. `side`
    is whose files are checked: "host" (host/), "agent" (agent/) or "names" (none)."""
    if side not in ("host", "agent", "names"):
        raise ValueError("side is host, agent or names, not %r" % (side,))
    found = Found()
    seen, kinds, commands, meters = set(), set(), set(), set()
    candidates = []
    for root in roots:
        root = Path(root)
        try:
            entries = sorted(p for p in root.iterdir() if (p / "integration.toml").is_file())
        except OSError:
            continue
        candidates += entries
    for directory in sorted(candidates, key=lambda p: p.name):
        name = directory.name
        if name in seen:
            continue
        seen.add(name)
        try:
            item = _load(directory, side)
            for label, value, taken in (
                    ("substrate kind", item.substrate and item.substrate.kind, kinds),
                    ("configure command", item.configure and item.configure.command, commands),
                    ("meter", item.meter and item.meter.name, meters)):
                if value and value in taken:
                    raise _Bad("the %s %s is already taken by another integration" % (label, value))
        except _Bad as e:
            found.problems.append("%s: %s" % (name, e))
            continue
        if item.substrate:
            kinds.add(item.substrate.kind)
        if item.configure:
            commands.add(item.configure.command)
        if item.meter:
            meters.add(item.meter.name)
        found.integrations.append(item)
    return found


def load_module(path, name):
    """The module in the file at PATH, run under a name of its own. Raises whatever the file
    raises; a caller that must not fail on a broken extension catches Exception."""
    module_name = "nsight_integration_" + re.sub(r"[^A-Za-z0-9_]", "_", name) + "_" + Path(path).stem
    spec = importlib.util.spec_from_file_location(module_name, str(path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


class InstallError(Exception):
    """An installation that cannot be made as asked."""


def install(src, dest, side, knowledge=None, bin_dir=None):
    """Copy each integration of the source tree SRC (a directory holding `<name>/integration.toml`)
    to DEST/<name>/, for one side of the system; the names installed, in order.

      side "host"    the descriptor, host/ and agent/ (the host reads what the agent's side
                     declares); never tests/
      side "agent"   the descriptor and agent/ (the agent image); with KNOWLEDGE (a directory),
                     agent/knowledge/ is merged into it and leaves the copy; with BIN_DIR, each
                     file of agent/bin/ is made executable and linked there

    An integration already in DEST is replaced; the others there are left alone. Anything under SRC
    that is not an integration is skipped."""
    src, dest = Path(src), Path(dest)
    if side not in ("host", "agent"):
        raise InstallError("the side is host or agent, not %r" % side)
    if side == "host" and (knowledge or bin_dir):
        raise InstallError("knowledge and bin are the agent side's")
    names = sorted(d.name for d in src.iterdir() if (d / "integration.toml").is_file()) \
        if src.is_dir() else []
    dest.mkdir(parents=True, exist_ok=True)
    skip = shutil.ignore_patterns("__pycache__")
    for name in names:
        out = dest / name
        if out.exists():
            shutil.rmtree(out)
        out.mkdir()
        shutil.copy2(src / name / "integration.toml", out / "integration.toml")
        for part in (("host", "agent") if side == "host" else ("agent",)):
            if (src / name / part).is_dir():
                shutil.copytree(src / name / part, out / part, ignore=skip, symlinks=True)
        agent = out / "agent"
        if knowledge and (agent / "knowledge").is_dir():
            shutil.copytree(agent / "knowledge", knowledge, dirs_exist_ok=True)
            shutil.rmtree(agent / "knowledge")
        if bin_dir and (agent / "bin").is_dir():
            Path(bin_dir).mkdir(parents=True, exist_ok=True)
            for tool in sorted(f for f in (agent / "bin").iterdir() if f.is_file()):
                tool.chmod(0o755)
                link = Path(bin_dir) / tool.name
                if link.is_symlink() or link.exists():
                    raise InstallError("%s: %s is already on the path" % (name, tool.name))
                link.symlink_to(tool.resolve())
    return names


def live_sockets(found, directory):
    """The socket paths, relative to the clone, of the brokers whose helper has started: those
    with a socket of their name in DIRECTORY (the clone's .nsight, or the host-only directory the
    sockets are bound in where they are forwarded). A link or a plain file of that name is not
    one, and a DIRECTORY that is a link is not entered."""
    try:
        dfd = os.open(str(directory), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return []
    out = []
    try:
        for name, _ in found.brokers():
            try:
                if stat.S_ISSOCK(os.stat(Path(broker_socket(name)).name, dir_fd=dfd,
                                         follow_symlinks=False).st_mode):
                    out.append(broker_socket(name))
            except OSError:
                continue
    finally:
        os.close(dfd)
    return out
