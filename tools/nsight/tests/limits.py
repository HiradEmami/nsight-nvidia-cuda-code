# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run code under test with hard limits, so a test against unfixed code fails fast instead of
exhausting the machine (a FIFO that hangs, /dev/zero read into memory, a sparse file copied,
a deep recursion, a fork bomb), and so nothing it started outlives the test, even when the
test runner itself is killed.

run_limited(argv) starts a small guard process (GUARD, below) that makes its own session,
sets rlimits and runs the command as its child. The guard kills the command's whole process
tree (its group, and every descendant found through the ppid chain, which catches those that
started their own session, as nsight-clone-git does) when the command ends, and also when its
own parent (the test runner) goes away: it polls getppid() every 50 ms, so even a runner
killed with SIGKILL leaves nothing behind. The runner side keeps a registry of live guards
killed from SIGTERM/SIGHUP handlers and atexit, and a memory watchdog that sums the
RSS of the whole tree every 50 ms (macOS enforces neither RLIMIT_AS nor RLIMIT_DATA).

Daemons: each run is tagged (NSIGHT_LIMITS_TAG in the environment), and the guard also kills its
own process group. What double-forks AND leaves the session escapes tree and group: on Linux
the guard is a child subreaper (PR_SET_CHILD_SUBREAPER), so it stays in the tree; on macOS it
is found only through the tag, which `ps -e` shows for most programs but not for Python.app's
(an escaped Python daemon outlives the test there until it ends). Such a daemon holding the
output pipes does not hang run_limited: the read after a kill is bounded too.
Known gaps: the 50 ms watchdog lets a fast allocation overshoot briefly (300 MB in 18 ms was
measured) before it kills; macOS has no memory rlimit to stop it sooner.
"""
import atexit
import os
import signal
import subprocess
import sys
import threading

MEM_MAX = 512 << 20       # bytes of resident memory, summed over the command's process tree
CPU_MAX_S = 20
FSIZE_MAX = 64 << 20      # the largest file the command may write
POLL_S = 0.05

# The guard: argv = [python, -c, GUARD, fsize, cpu, mem, cmd...]. It makes its own session,
# runs cmd under rlimits, and on cmd's end or its parent's death kills cmd's whole tree.
GUARD = r'''
import os, resource, signal, subprocess, sys, time
fsize, cpu, mem = (int(x) for x in sys.argv[1:4])
cmd = sys.argv[4:]
parent = os.getppid()
os.setsid()
tag = os.environ.get("NSIGHT_LIMITS_TAG", "")
try:  # Linux: orphans of the command are reparented to the guard, not to init
    import ctypes
    ctypes.CDLL(None).prctl(36, 1, 0, 0, 0)  # PR_SET_CHILD_SUBREAPER
except Exception:
    pass

def limits():
    for res, value in ((resource.RLIMIT_CPU, cpu), (resource.RLIMIT_FSIZE, fsize),
                       (getattr(resource, "RLIMIT_AS", None), mem),
                       (getattr(resource, "RLIMIT_DATA", None), mem)):
        if res is not None:
            try:
                resource.setrlimit(res, (value, value))
            except (ValueError, OSError):
                pass

def tree(root):
    try:
        out = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True,
                             timeout=5).stdout
    except Exception:
        return []
    kids = {}
    for line in out.splitlines():
        f = line.split()
        if len(f) == 2:
            kids.setdefault(int(f[1]), []).append(int(f[0]))
    found, todo = [], [root]
    while todo:
        p = todo.pop()
        for c in kids.get(p, []):
            found.append(c)
            todo.append(c)
    return found

def tagged():
    """Processes carrying this run's tag in their environment: a double-forked daemon that
    left both the tree and the group still has it."""
    if not tag:
        return []
    try:
        out = subprocess.run(["ps", "-axeww", "-o", "pid=,command="], capture_output=True,
                             text=True, timeout=5).stdout
    except Exception:
        return []
    me = os.getpid()
    return [int(l.split()[0]) for l in out.splitlines()
            if ("NSIGHT_LIMITS_TAG=" + tag) in l and l.split()[0].isdigit()
            and int(l.split()[0]) != me]

def group():
    """The guard's own process group (a daemon that left the tree but not the group)."""
    try:
        out = subprocess.run(["ps", "-axo", "pid=,pgid="], capture_output=True, text=True,
                             timeout=5).stdout
    except Exception:
        return []
    me = os.getpid()
    return [int(f[0]) for f in (l.split() for l in out.splitlines())
            if len(f) == 2 and f[1] == str(me) and f[0] != str(me)]

def kill_all():
    for p in tree(os.getpid()) + tagged():
        try:
            os.kill(p, signal.SIGKILL)
        except OSError:
            pass
    try:
        os.killpg(0, signal.SIGKILL)  # the group, the guard last
    except OSError:
        pass

for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
    signal.signal(s, lambda *a: kill_all())
try:
    child = subprocess.Popen(cmd, preexec_fn=limits)
except OSError as e:
    sys.stderr.write("guard: %s\n" % e)
    os._exit(127)
while True:
    rc = child.poll()
    if rc is not None or os.getppid() != parent:
        for p in tree(os.getpid()) + group() + tagged():
            try:
                os.kill(p, signal.SIGKILL)
            except OSError:
                pass
        if rc is None:
            kill_all()
        os._exit(rc if rc >= 0 else 128 - rc)
    time.sleep(0.05)
'''

_SIGNALS = (signal.SIGTERM, signal.SIGHUP)  # handled by kill_all (SIGINT stays unittest's)
_LIVE = set()          # guard pids (each leads its own group)
# Reentrant: the signal handler's kill_all() runs on the main thread, which may hold it.
_LOCK = threading.RLock()


def _tree(root):
    """Every descendant of `root`, through the ppid chain."""
    try:
        out = subprocess.run(["ps", "-axo", "pid=,ppid=,rss="], capture_output=True, text=True,
                             timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return [], 0
    kids, rss = {}, {}
    for line in out.splitlines():
        f = line.split()
        if len(f) == 3 and all(x.isdigit() for x in f):
            kids.setdefault(int(f[1]), []).append(int(f[0]))
            rss[int(f[0])] = int(f[2]) * 1024
    found, todo = [], [root]
    while todo:
        p = todo.pop()
        for c in kids.get(p, []):
            found.append(c)
            todo.append(c)
    return found, rss.get(root, 0) + sum(rss.get(p, 0) for p in found)


def _tagged(tag):
    try:
        out = subprocess.run(["ps", "-axeww", "-o", "pid=,command="], capture_output=True,
                             text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [int(l.split()[0]) for l in out.splitlines()
            if ("NSIGHT_LIMITS_TAG=" + tag) in l and l.split()[0].isdigit()]


def _sweep(tag, settle_s=1.0):
    """Kill what still carries `tag` (escaped the tree and the group: a double fork), until
    two scans in a row find nothing (a fork in flight during one scan shows up in the next)."""
    import time
    deadline, quiet = time.monotonic() + settle_s, 0
    while time.monotonic() < deadline and quiet < 2:
        found = _tagged(tag)
        quiet = 0 if found else quiet + 1
        for p in found:
            try:
                os.kill(p, signal.SIGKILL)
            except OSError:
                pass
        time.sleep(0.1)


def _kill(guard, tag=None):
    for p in _tree(guard)[0] + (_tagged(tag) if tag else []):
        try:
            os.kill(p, signal.SIGKILL)
        except OSError:
            pass
    try:
        os.killpg(guard, signal.SIGKILL)
    except OSError:
        pass


_TRACKED = []          # Popen objects tests started themselves (track())
_TAGS = set()          # tags of runs still in progress


def track(proc):
    """A subprocess a test starts outside run_limited (a broker, a fake driver): killed with
    its descendants at the runner's exit or on SIGTERM/SIGHUP, should the test's own cleanup
    never run. Returns proc."""
    with _LOCK:
        _TRACKED.append(proc)
    return proc


def kill_all():
    """Kill every command still running under run_limited, every tracked process, and every
    other descendant of this runner (each with its whole tree)."""
    with _LOCK:
        live, tags = list(_LIVE), list(_TAGS)
        # a tracked process already waited for is gone: its pid may be someone else's now
        tracked = [p.pid for p in _TRACKED if p.poll() is None]
    for g in live:
        _kill(g)
    for t in tags:
        for p in _tagged(t):
            try:
                os.kill(p, signal.SIGKILL)
            except OSError:
                pass
    for p in tracked + _tree(os.getpid())[0]:
        for c in _tree(p)[0] + [p]:
            try:
                os.kill(c, signal.SIGKILL)
            except OSError:
                pass


def _on_signal(signum, frame, _previous={}):
    kill_all()
    prev = _previous.get(signum)
    if callable(prev):
        prev(signum, frame)
    elif prev == signal.SIG_IGN:
        return
    else:
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)


def _install():
    atexit.register(kill_all)
    if threading.current_thread() is not threading.main_thread():
        return
    for s in _SIGNALS:
        try:
            _on_signal.__defaults__[0][s] = signal.getsignal(s)
            signal.signal(s, _on_signal)
        except (ValueError, OSError):
            pass


_install()


class Limited(subprocess.CompletedProcess):
    """A CompletedProcess that also says why it was stopped: None, "timeout" or "memory"."""
    stopped = None


def run_limited(argv, timeout=30, fsize=FSIZE_MAX, mem=MEM_MAX, input=None, text=True, **kw):
    """subprocess.run(argv, capture_output=True, text=True, ...) under the limits above (`mem`
    in place of MEM_MAX). Returns a Limited result (never raises TimeoutExpired: .stopped says
    why it ended)."""
    kw.setdefault("stdin", subprocess.DEVNULL if input is None else subprocess.PIPE)
    tag = os.urandom(8).hex()
    kw["env"] = dict(kw.get("env") or os.environ, NSIGHT_LIMITS_TAG=tag)
    guard = [sys.executable, "-c", GUARD, str(fsize), str(CPU_MAX_S), str(mem)] + \
        [os.fspath(a) for a in argv]
    proc = subprocess.Popen(guard, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=text,
                            **kw)
    with _LOCK:
        _LIVE.add(proc.pid)
        _TAGS.add(tag)
    stopped = []
    done = threading.Event()

    def watch():
        while not done.wait(POLL_S):
            if _tree(proc.pid)[1] > mem:
                stopped.append("memory")
                _kill(proc.pid, tag)
                return
    watcher = threading.Thread(target=watch, daemon=True)
    # The watcher starts with _SIGNALS blocked (a thread inherits its creator's mask). Python
    # runs a signal's handler only on the main thread; a signal the watcher took (it can: it
    # unblocks its signals after each fork of ps) would leave the main thread asleep in
    # communicate() until `timeout`, the commands running.
    unblocked = signal.pthread_sigmask(signal.SIG_BLOCK, _SIGNALS)
    try:
        watcher.start()
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, unblocked)
    try:
        try:
            out, err = proc.communicate(input, timeout=timeout)
        except subprocess.TimeoutExpired:
            stopped.append("timeout")
            _kill(proc.pid, tag)
            try:  # a daemon that escaped and still holds the pipes: not waited for forever
                out, err = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                _kill(proc.pid, tag)
                for f in (proc.stdout, proc.stderr):
                    f.close()
                out, err = ("", "") if text else (b"", b"")
    finally:
        done.set()
        if proc.poll() is None:  # (an ended guard has already killed its tree)
            _kill(proc.pid, tag)
            proc.kill()
            proc.wait()
        _sweep(tag)
        with _LOCK:
            _LIVE.discard(proc.pid)
            _TAGS.discard(tag)
    result = Limited(argv, proc.returncode, out, err)
    result.stopped = stopped[0] if stopped else None
    return result



# ── tests that call the code under test in-process ───────────────────────────
# A runaway there (a FIFO opened blocking, /dev/zero read whole, a sparse file copied) would
# be the test runner's own: nothing in-process can stop a read of /dev/zero. @isolated runs
# the test method in a child `python -m unittest <id>` under run_limited instead.

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def isolated(timeout=60):
    def deco(fn):
        import functools

        @functools.wraps(fn)
        def wrapper(self, *a, **kw):
            if os.environ.get("NSIGHT_ISOLATED_TEST") == self.id():
                return fn(self, *a, **kw)
            # An id under tests. runs from the repository; any other from the directory of the
            # test's own file (a suite run with `discover -s`), with the repository on the path
            # for its imports of tests.*.
            cwd = (_REPO if self.id().startswith("tests.") else
                   os.path.dirname(os.path.abspath(sys.modules[type(self).__module__].__file__)))
            path = os.pathsep.join(p for p in (_REPO, os.environ.get("PYTHONPATH")) if p)
            r = run_limited([sys.executable, "-m", "unittest", self.id()], timeout=timeout,
                            cwd=cwd, env=dict(os.environ, NSIGHT_ISOLATED_TEST=self.id(), PYTHONPATH=path))
            if r.stopped or r.returncode != 0:
                self.fail("in its limited child (%s): %s" % (r.stopped or "failed",
                                                              r.stderr[-3000:]))
        return wrapper
    return deco
