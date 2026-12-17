# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""An integration's own Python environment on the operator's host.

An integration whose host code needs packages beyond the standard library has a virtual
environment of its own at $NSIGHT_HOME/<integration>/venv, made by `nsight configure <integration>`
from the packages the integration lists (host/requirements.txt). Nothing else makes one, and
no integration shares another's. An integration that needs none (the local one) has none.

  venv_path(nsight_home, name)                      where the integration's venv is
  venv_python(nsight_home, name, module)            its interpreter when it runs and imports `module`,
                                                 else None
  ensure(nsight_home, name, requirements, module)   the interpreter; the venv is made first when
                                                 it is missing or cannot import `module`
  reexec(python, script, argv)                   continue as `script` under `python`, unless this
                                                 process already runs in that venv
  HostEnv(name, module, requirements, sdk)       one integration's environment, the calls above
                                                 bound to its name, module and requirements

Stdlib only.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

PROBE_TIMEOUT_S = 30
INSTALL_TIMEOUT_S = 900
# The lines of an installer's output an error message carries.
TAIL_LINES = 8
# Set by reexec for the process it starts: an interpreter that is a wrapper (its sys.prefix is
# not the venv's) would otherwise be started again and again.
REEXEC_MARK = "NSIGHT_HOSTENV_REEXEC"


class HostEnvError(Exception):
    """The environment could not be made; the message says what the installer said."""


def venv_path(nsight_home, name):
    return Path(nsight_home) / name / "venv"


def _python(venv):
    return Path(venv) / "bin" / "python"


def _imports(python, module):
    try:
        done = subprocess.run([str(python), "-c", "import %s" % module],
                              capture_output=True, timeout=PROBE_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def venv_python(nsight_home, name, module):
    """The interpreter of the integration's venv when it runs and imports `module`, else None."""
    python = _python(venv_path(nsight_home, name))
    return python if python.is_file() and _imports(python, module) else None


def _run(argv, what):
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=INSTALL_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as e:
        raise HostEnvError("%s: %s" % (what, type(e).__name__)) from None
    if done.returncode != 0:
        said = (done.stderr or done.stdout or "").strip().splitlines()[-TAIL_LINES:]
        raise HostEnvError("%s failed:\n  %s" % (what, "\n  ".join(said)))


def ensure(nsight_home, name, requirements, module, say=lambda text: None):
    """The interpreter of the integration's venv, made from `requirements` when the venv is
    missing or cannot import `module` (`say` is told before the slow part). HostEnvError when
    it cannot be made."""
    python = venv_python(nsight_home, name, module)
    if python is not None:
        return python
    venv = venv_path(nsight_home, name)
    say("Making the %s integration's Python environment in %s (once; this can take a minute)"
        % (name, venv))
    venv.parent.mkdir(parents=True, exist_ok=True)
    python = _python(venv)
    uv = shutil.which("uv")
    if uv:
        _run([uv, "venv", "--quiet", "--allow-existing", "--python", sys.executable, str(venv)],
             "making %s" % venv)
        _run([uv, "pip", "install", "--quiet", "--python", str(python), "-r", str(requirements)],
             "installing %s" % requirements)
    else:
        _run([sys.executable, "-m", "venv", str(venv)], "making %s" % venv)
        _run([str(python), "-m", "pip", "install", "--quiet", "-r", str(requirements)],
             "installing %s" % requirements)
    if not _imports(python, module):
        raise HostEnvError("%s installed, but `%s` does not import in %s" % (requirements, module,
                                                                          venv))
    return python


def reexec(python, script, argv):
    """Continue as `script` with `argv` under `python`, replacing this process; nothing when this
    process already runs in that interpreter's venv."""
    venv = Path(python).parent.parent
    if Path(sys.prefix).resolve() == venv.resolve() or os.environ.get(REEXEC_MARK) == str(venv):
        return
    os.environ[REEXEC_MARK] = str(venv)  # the new process sees it, whatever its sys.prefix says
    sys.stdout.flush()  # exec drops what is still buffered (a pipe buffers)
    sys.stderr.flush()
    os.execv(str(python), [str(python), str(script), *argv])


class HostEnv:
    """The environment of the integration `name`: its venv usable when it imports `module`, made
    from `requirements`; `sdk` is what a message calls the package it imports."""

    def __init__(self, name, module, requirements, sdk):
        self.name, self.module, self.requirements, self.sdk = name, module, requirements, sdk

    def venv_path(self, nsight_home):
        return venv_path(nsight_home, self.name)

    def venv_python(self, nsight_home):
        return venv_python(nsight_home, self.name, self.module)

    def ensure(self, nsight_home, say=lambda text: None):
        return ensure(nsight_home, self.name, self.requirements, self.module, say)
