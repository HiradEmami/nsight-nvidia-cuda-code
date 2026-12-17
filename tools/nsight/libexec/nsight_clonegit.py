# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Host-side git on the agent's clone, for the host only (never in the agent image): git_cmd
and git_env (the protected command and its environment), git_names (a bounded listing), and
the git version they need. nsight_session, nsight-clone-git and the brokers' trees and request run
every git command on a clone through them.
"""
import functools
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

# Host-side git on the agent's clone. The agent writes all of the clone, .git included: its
# config (and any file it includes), hooks, info/attributes, .gitattributes, submodules'
# own .git dirs. Git runs programs those name: core.fsmonitor and hooks on most commands,
# filter.<driver>.clean for `status` on a file .gitattributes gives that driver, gpg.program
# for `log` when log.showSignature is set, and more. So every host-side git command on the
# clone is git_cmd(root, ...) run with git_env(root) (libexec/nsight-clone-git for shell):
#  - git must be >= 2.32 (GIT_CONFIG_COUNT is 2.31, GIT_CONFIG_GLOBAL 2.32: an older git
#    silently ignores them, so it is refused, never run unprotected);
#  - the environment is an allow-list (no inherited GIT_*), without system or global config,
#    with GIT_DIR=<root>/.git (which must be a real directory) and GIT_WORK_TREE=<root>, so a
#    .git file, a symlink or core.worktree cannot point git elsewhere; PATH keeps only
#    absolute entries (git's cwd is the clone: a "." entry would run the agent's programs);
#  - a planted "partial clone" makes git fetch a missing object from its promisor remote,
#    running remote.<r>.uploadpack or a transport/remote helper the agent chose, on any
#    command. GIT_NO_LAZY_FETCH=1 stops that on git >= 2.44. On 2.32-2.43 only
#    GIT_ALLOW_PROTOCOL="_" stands in the way (it beats every
#    protocol.*.allow): the one allowed transport is "_", which no real transport is, and
#    whose helper `git remote-_` cannot be an alias (a config variable name has no "_"), so
#    it can only be a git-remote-_ the operator installed on an absolute PATH entry. (An
#    EMPTY GIT_ALLOW_PROTOCOL would allow the transport "", reachable as "::url" or an
#    empty remote.<r>.vcs, whose helper `git remote-` IS an alias the agent can define.)
#    Verified on 2.54 with GIT_NO_LAZY_FETCH removed (tests.test_clone_git
#    LazyFetchBeforeGit244), not on a real older git;
#  - every key in the clone's effective config (read with `git config --list --includes`,
#    which runs nothing) that names a program is overridden empty: the driver names in
#    filter.*, diff.*, merge.*, hook.* are the agent's to choose, so they are found, not
#    listed here; config hooks are disabled, filters made optional;
#  - then GIT_PINNED, which wins.
# The overrides travel as GIT_CONFIG_COUNT/KEY_n/VALUE_n (any subsection, even with '='),
# which child gits inherit. Commands only read the clone; `status` never descends into
# submodules (their config is not read here).
# Both the .git check and the config read come before the command (check, then use): a
# clone the agent is still writing can change in between. So a command on a RUNNING clone
# (log for `nsight session ls`, upload-pack for accept, ls-files for the brokers) relies only
# on the environment and GIT_PINNED, never on the overrides found in its config, and a
# command that uses drivers (status) is never run on a running clone (nsight-session-rm).
# core.fsmonitor is pinned empty: on 2.36+ it is a bool ("" is false), on 2.32-2.35 a hook
# path, where git treats "" as unset (whereas "false" would run a program named false).
GIT_PINNED = (
    ("core.fsmonitor", ""),  # empty: off, as a bool (2.36+) and as a hook path (older)
    ("core.hooksPath", "/dev/null"),
    ("core.pager", "cat"),
    ("core.editor", ":"),
    ("core.askPass", ""),
    ("core.sshCommand", "false"),
    ("core.alternateRefsCommand", ""),
    ("core.attributesFile", "/dev/null"),
    ("credential.helper", ""),
    ("diff.external", ""),
    ("diff.submodule", "short"),
    ("diff.ignoreSubmodules", "all"),
    ("status.submoduleSummary", "false"),
    ("submodule.recurse", "false"),
    ("fetch.recurseSubmodules", "false"),
    ("gpg.program", "false"),
    ("gpg.openpgp.program", "false"),
    ("gpg.x509.program", "false"),
    ("gpg.ssh.program", "false"),
    ("gpg.ssh.defaultKeyCommand", ""),
    ("log.showSignature", "false"),
    ("gc.auto", "0"),
    ("maintenance.auto", "false"),
    ("protocol.allow", "never"),
)

# A config variable with one of these names holds a program to run (filter.<d>.clean,
# diff.<d>.textconv, merge.<d>.driver, hook.<h>.command, trailer.<t>.command,
# credential.<url>.helper, mergetool.<t>.cmd, ...).
GIT_COMMAND_VARS = frozenset((
    "command", "program", "textconv", "driver", "clean", "smudge", "process", "helper", "cmd",
    "sshcommand", "askpass", "fsmonitor", "pager", "editor", "gitproxy",
    "alternaterefscommand", "hookspath", "defaultkeycommand", "external", "uploadpack",
    "receivepack", "tocmd", "cccmd", "smtpserver"))
# remote.<r>.vcs is left alone: emptied it would name the transport "" (see above).

# The only transport GIT_ALLOW_PROTOCOL allows (an empty list would allow "").
GIT_ALLOW_PROTOCOL = "_"

# Above this many overrides the environment could overflow (E2BIG): refused instead.
GIT_MAX_OVERRIDES = 2000
# git with GIT_CONFIG_COUNT (2.31) and GIT_CONFIG_GLOBAL (2.32).
GIT_MIN_VERSION = (2, 32)

# What git on the clone keeps of the operator's environment variables.
GIT_ENV_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "TERM", "TMPDIR",
                "TZ", "USER", "LOGNAME", "GIT_PROTOCOL")

# The longest a host-side git listing may take (the clone is the agent's: it can be huge).
GIT_TIMEOUT_S = 60


def git_cmd(root, *args):
    """A git command line for the agent's clone at `root`; run it with git_env(root).
    `status` never looks into submodules."""
    args = list(args)
    if args[:1] == ["status"]:
        args.insert(1, "--ignore-submodules=all")
    return [git_binary(), "--no-pager", "-C", os.path.abspath(root), *args]


def git_overrides(listed):
    """(key, value) overrides for a clone whose effective config is `listed` ((key, value)
    pairs as `git config --list` names them): every program-bearing key emptied, filters
    optional, config hooks off, pagers off; then GIT_PINNED."""
    pairs = []
    for key, _ in listed:
        section, _, rest = key.partition(".")
        sub, _, var = rest.rpartition(".")
        section, var = section.lower(), var.lower()
        if section == "pager":
            pairs.append((key, "false"))
        elif var in GIT_COMMAND_VARS:
            pairs.append((key, ""))
        if section == "filter" and sub:
            pairs.append(("filter.%s.required" % sub, "false"))
        if section == "hook" and sub:
            pairs.append(("hook.%s.enabled" % sub, "false"))
        if section == "submodule" and sub and var == "update":
            pairs.append((key, "none"))  # "!command" runs a program
    pinned = {k.lower() for k, _ in GIT_PINNED}
    seen, out = set(), []
    for pair in pairs:
        if pair not in seen and pair[0].lower() not in pinned:
            seen.add(pair)
            out.append(pair)
    return out + list(GIT_PINNED)


def parse_git_version(line):
    """(major, minor, patch) from `git --version` output: "git version 2.39.3 (Apple
    Git-145)", "2.45.1.windows.1", "2.50.0-rc1", "2.31.0.rc2"."""
    m = re.match(r"git version (\d+)\.(\d+)(?:\.(\d+))?", line.strip())
    if not m:
        raise ValueError("cannot tell the git version from %r" % line.strip()[:80])
    return tuple(int(g or 0) for g in m.groups())


def git_path_env():
    """The PATH host-side git on a clone runs with: the operator's, absolute entries only
    (git's cwd is the clone: a "." entry would find the agent's programs)."""
    return os.pathsep.join(p for p in os.environ.get("PATH", os.defpath).split(os.pathsep)
                           if os.path.isabs(p))


def git_binary():
    """The absolute path of the git that commands on a clone run: the one the version gate
    checks."""
    found = shutil.which("git", path=git_path_env())
    if not found:
        raise ValueError("no git on PATH")
    return os.path.abspath(found)


@functools.lru_cache(maxsize=None)
def _git_version_of(binary):
    try:
        out = subprocess.run([binary, "--version"], stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, timeout=GIT_TIMEOUT_S,
                             check=True).stdout
    except (OSError, subprocess.SubprocessError) as e:
        raise ValueError("cannot run git --version: %s" % e)
    return parse_git_version(out)


def git_version():
    return _git_version_of(git_binary())


def _git_base_env(root):
    version = git_version()
    if version[:2] < GIT_MIN_VERSION:
        raise ValueError("git %d.%d is older than 2.32; nsight needs git >= 2.32 to run git "
                         "safely on an agent clone" % version[:2])
    root = Path(os.path.abspath(root))  # GIT_DIR is read after `git -C root` changed directory
    dotgit = root / ".git"
    if dotgit.is_symlink() or not dotgit.is_dir():
        raise ValueError("%s is not a directory: git is not run on this clone" % dotgit)
    env = {k: os.environ[k] for k in GIT_ENV_KEEP if k in os.environ}
    env["PATH"] = git_path_env()
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null", GIT_ATTR_NOSYSTEM="1",
               GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_PAGER="cat", PAGER="cat",
               GIT_NO_REPLACE_OBJECTS="1", GIT_ALLOW_PROTOCOL=GIT_ALLOW_PROTOCOL,
               GIT_NO_LAZY_FETCH="1",
               GIT_DIR=str(dotgit), GIT_WORK_TREE=str(root))
    return env


def git_config_listed(env):
    """The (key, value) pairs of the effective config git sees with `env` (includes
    followed). Reading config runs nothing."""
    try:
        out = subprocess.run([git_binary(), "config", "--list", "--includes", "-z"], env=env,
                             stdin=subprocess.DEVNULL, capture_output=True, check=True,
                             timeout=GIT_TIMEOUT_S).stdout
    except subprocess.TimeoutExpired:
        raise ValueError("git config did not finish within %g s in %s"
                         % (GIT_TIMEOUT_S, env.get("GIT_WORK_TREE")))
    listed = []
    for entry in out.split(b"\0"):
        if entry:
            key, _, value = entry.decode(errors="surrogateescape").partition("\n")
            listed.append((key, value))
    return listed


def git_env(root):
    """The environment for git_cmd(root, ...): see the comment above GIT_PINNED. Raises
    ValueError when <root>/.git is not a directory, CalledProcessError when its config does
    not parse."""
    env = _git_base_env(root)
    pairs = git_overrides(git_config_listed(env))
    if len(pairs) > GIT_MAX_OVERRIDES:
        raise ValueError("the clone's config names %d programs to neutralize, more than %d: "
                         "git is not run on it" % (len(pairs), GIT_MAX_OVERRIDES))
    env["GIT_CONFIG_COUNT"] = str(len(pairs))
    for i, (key, value) in enumerate(pairs):
        env["GIT_CONFIG_KEY_%d" % i] = key
        env["GIT_CONFIG_VALUE_%d" % i] = value
    return env


def _read_names(stream, limit):
    """NUL-separated names from `stream`, read in chunks; at most limit + 1 (a caller sees
    there were more) when `limit` is set, so a huge listing is never held whole."""
    names, rest = [], b""
    while limit is None or len(names) <= limit:
        chunk = stream.read(1 << 16)
        if not chunk:
            break
        parts = (rest + chunk).split(b"\0")
        rest = parts.pop()
        names += [p.decode() for p in parts if p]
    if rest and (limit is None or len(names) <= limit):
        names.append(rest.decode())
    return names if limit is None else names[:limit + 1]


def git_names(root, args, limit=None):
    """The names `git <args>` (with -z) prints, read as they come (see _read_names). Raises
    ValueError when git takes longer than GIT_TIMEOUT_S, CalledProcessError when it fails."""
    env = git_env(root)
    cmd = git_cmd(root, *args)
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env=env)
    except OSError as e:
        raise ValueError("cannot run git in %s: %s" % (root, e.strerror or e))
    expired = threading.Event()

    def expire():
        expired.set()
        proc.kill()
    timer = threading.Timer(GIT_TIMEOUT_S, expire)
    timer.daemon = True
    timer.start()
    try:
        names = _read_names(proc.stdout, limit)
        if limit is not None and len(names) > limit:
            proc.kill()  # past the limit: the rest is never read
    except BaseException:
        proc.kill()
        raise
    finally:
        proc.stdout.close()
        rc = proc.wait()
        timer.cancel()
    if expired.is_set():
        raise ValueError("git %s did not finish within %g s in %s" % (args[0], GIT_TIMEOUT_S, root))
    if limit is not None and len(names) > limit:
        return names
    if rc != 0:
        raise subprocess.CalledProcessError(rc, cmd)
    return names

