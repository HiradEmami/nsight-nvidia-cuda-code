# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""An integration's or agent's private file in $NSIGHT_HOME/credentials/<name>/<file>: read without
following a symlink and refused when group or others can read it; written atomically, the
directory 0700 and the file 0600. The caller checks what the file holds.

  read_text(nsight_home, name, file, error, fix)  the file's text; None when there is no file.
                                          `error` is the integration's exception, raised with
                                          `fix` (the command that makes the file)
  read(nsight_home, name, file, error, fix)  the file's JSON value; None when there is no file;
                                          NOT_JSON when it holds no JSON (the integration's
                                          check refuses it as it refuses any other unusable
                                          value)
  private_dir(nsight_home, name)             credentials/<name>, created 0700
  write_text(nsight_home, name, file, text)  text, replacing the file
  write(nsight_home, name, file, data)       data as JSON, replacing the file
  write_atomic(path, text, mode)          any host file, through a same-directory temp file
                                          with MODE from birth and os.replace

Host-side only (the agent image never reads a credential).
"""
import json
import os
import tempfile
from pathlib import Path

NOT_JSON = object()


def read_text(nsight_home, name, file, error, fix):
    d = Path(nsight_home) / "credentials" / name
    f = d / file
    try:
        if d.is_symlink():
            raise error("%s is a symlink; run '%s'" % (d, fix))
        fd = os.open(f, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise error("%s: %s" % (f, e.strerror)) from None
    with os.fdopen(fd) as fh:
        if os.fstat(fh.fileno()).st_mode & 0o077:
            raise error("%s is readable by group or others; run: chmod 600 %s" % (f, f))
        try:
            return fh.read()
        except OSError as e:
            raise error("%s: %s" % (f, e.strerror)) from None


def read(nsight_home, name, file, error, fix):
    try:
        text = read_text(nsight_home, name, file, error, fix)
    except UnicodeDecodeError:
        return NOT_JSON
    if text is None:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return NOT_JSON


def private_dir(nsight_home, name):
    creds = Path(nsight_home) / "credentials"
    d = creds / name
    for p in (creds, d):
        p.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)
    return d


def write_text(nsight_home, name, file, text):
    write_atomic(private_dir(nsight_home, name) / file, text, 0o600)


def write(nsight_home, name, file, data):
    write_text(nsight_home, name, file, json.dumps(data))


def write_atomic(path, text, mode):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
