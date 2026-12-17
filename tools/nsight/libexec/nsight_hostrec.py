# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A session's host record ($NSIGHT_HOME/sessions/<name>/host.json), read and validated.

The record is a JSON file the operator may edit by hand, and its values reach git, podman
and the terminal. Every host-side reader goes through load() (or
`nsight-hostrec field NAME KEY` from shell), which keeps only what passes its field's rule, except
two that read it raw: nsight-summary's _read_caps, which applies nsight_pricing.parse_limits
itself, and bash completion, which takes alias-shaped values only:

  name         the session's own name (always)
  source       an absolute existing directory, outside and not around the sessions dir or
               NSIGHT_HOME (by identity, nsight_pathid), with a .git directory owned by the
               operator (check_source); else left out, with the reason in source_error
  source_text  the recorded source as printable text (for display only; never run git there)
  branch       exactly nsight/<name>
  base         a ref name (REF_RE, no leading '-', no '..'); else left out (callers use main)
  alias        a session-name-shaped alias ([a-z][a-z0-9-]{2,63})
  created, operator   printable text, at most 200 characters
  mounts       [{host, container}]: host passes check_host_dir (its real path is stored),
               container is absolute without ':' or ','; others left out (in mount_errors)
  integrations {name: bool}: whether each integration is set up (nsight_status.set_up): one that
               names a setup file when the file exists, one that names none when its offline
               status says ok
  notify       bool: whether operator email is set up (`nsight configure notify` saved it)
  backend      claude or codex (absent: claude); any other value is left out, with the reason
               in backend_error
  limits       the operator's caps, as nsight_pricing.parse_limits keeps them: {max_cycles:
               int >= 1, cost_usd: {meter: float}}, either key absent when unset, an invalid
               entry left out (always present, {} when none)
  limit_errors one reason per invalid limit entry, [] when none

Every pattern is matched whole (fullmatch): a trailing newline never passes.

Writers go through init(), update(), set_limit() and unset_limit(): one record at a time under an exclusive lock (an alias
also under the sessions directory's, and refused when another session has it), written in
place (every launch bind-mounts the file read-only into the agent, and the mount keeps the file
it was made from). Stdlib only.
"""
import fcntl
import json
import os
import re
import stat
import time
from pathlib import Path

import nsight_pathid
import nsight_pricing

MAX_MOUNTS = 16
RECORD_MAX = 64 << 10
NAME_RE = re.compile(r"[a-z][a-z0-9-]{2,63}")
INTEGRATION_RE = re.compile(r"[a-z][a-z0-9-]{1,31}")  # an integration directory name
REF_RE = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._/-]{0,199}")
BACKENDS = ("claude", "codex")
# Printable text: no C0/C1 control, zero-width, bidi or BOM character (the operator sees it).
TEXT_RE = re.compile(r"[^\x00-\x1f\x7f-\x9f​-‏‪-‮⁦-⁩﻿]{0,4096}")


class Refused(Exception):
    pass


def shown(value):
    """A value as the operator sees it: repr-escaped, bounded."""
    return ascii(value)[:200]


def sessions_dir():
    return Path(os.environ.get("NSIGHT_SESSIONS") or Path.home() / ".nsight-sessions")


def nsight_home():
    return Path(os.environ.get("NSIGHT_HOME") or Path.home() / ".nsight")


def is_text(v, limit=4096):
    return isinstance(v, str) and len(v) <= limit and TEXT_RE.fullmatch(v) is not None


def agent_reach_refused(real):
    """Why `real` is in or around what the agent writes (by identity), or None."""
    return nsight_pathid.refused(real, (str(sessions_dir()), str(nsight_home())),
                              home=os.path.expanduser("~"))


def check_host_dir(host):
    """The real path of a host directory that may be bind-mounted into an agent, or Refused."""
    if not isinstance(host, str) or not host.startswith("/") or not is_text(host):
        raise Refused("not an absolute path: %s" % shown(host))
    real = os.path.realpath(host)
    if not os.path.isdir(real):
        raise Refused("not an existing directory: %s" % shown(host))
    if ":" in real or "," in real or not is_text(real):
        raise Refused("its real path has ':' or ',' in it: %s" % shown(real))
    why = agent_reach_refused(real)
    if why:
        raise Refused("%s: %s" % (shown(real), why))
    return real


def check_container_path(container):
    if not isinstance(container, str) or not container.startswith("/") or ":" in container \
            or "," in container or not is_text(container) or "/../" in container + "/":
        raise Refused("its container path is not absolute without ':' or ','")
    return container


def check_source(source):
    """The real path of a repository `nsight session accept` may fetch into, or Refused."""
    if not isinstance(source, str) or not source.startswith("/") or not is_text(source):
        raise Refused("not an absolute path: %s" % shown(source))
    real = os.path.realpath(source)
    if not os.path.isdir(real):
        raise Refused("%s is not an existing directory" % shown(real))
    why = agent_reach_refused(real)
    if why:
        raise Refused("%s: %s" % (shown(real), why))
    try:
        st = os.lstat(os.path.join(real, ".git"))
    except OSError:
        raise Refused("%s has no .git directory" % shown(real))
    if not stat.S_ISDIR(st.st_mode):
        raise Refused("%s/.git is not a directory: a git worktree or submodule checkout (a "
                      ".git file) or a symlink cannot be a session's source, because accept "
                      "runs git there and its real .git could be anywhere; use the main "
                      "repository" % shown(real))
    if st.st_uid != os.getuid():
        raise Refused("%s/.git is not owned by you" % shown(real))
    return real


def valid_base(base):
    return isinstance(base, str) and REF_RE.fullmatch(base) is not None \
        and not base.startswith("-") and ".." not in base


def path_of(name):
    return nsight_home() / "sessions" / name / "host.json"


def _read_fd(fd):
    data = b""
    while len(data) <= RECORD_MAX:
        chunk = os.read(fd, RECORD_MAX + 1 - len(data))
        if not chunk:
            break
        data += chunk
    return data


def raw(name):
    """The record as JSON says, {} when absent or unreadable; readers use load()."""
    try:
        fd = os.open(path_of(name), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return {}
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        data = _read_fd(fd)
    except OSError:
        return {}
    finally:
        os.close(fd)
    if len(data) > RECORD_MAX:
        return {}
    try:
        rec = json.loads(data)
    except ValueError:
        return {}
    return rec if isinstance(rec, dict) else {}


def rewrite(fd, old_len, new):
    """Replace the JSON document of OLD_LEN bytes in the file open at FD with NEW, in place: a
    running agent's bind mount of a file keeps the inode it was given, so a rename never reaches
    it. NEW is padded to the old length with whitespace first, so a reader that does not lock
    sees one whole JSON document at every point; then the file is cut to size."""
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(fd, new + b" " * max(0, old_len - len(new)))
    os.ftruncate(fd, len(new))
    os.fsync(fd)


def _write(name, change, create=False):
    """Apply `change` (rec -> None) to session `name`'s record under an exclusive lock and
    write it back in place. A record that is not a JSON object is Refused, never rewritten."""
    flags = os.O_RDWR | os.O_NOFOLLOW | (os.O_CREAT | os.O_EXCL if create else 0)
    try:
        fd = os.open(path_of(name), flags, 0o644)
    except FileExistsError:
        raise Refused("session %s already has a host record" % name)
    except OSError as e:
        raise Refused("cannot open %s: %s" % (path_of(name), e.strerror))
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        old = _read_fd(fd)
        try:
            rec = json.loads(old) if old.strip() else {}
        except ValueError:
            rec = None
        if not isinstance(rec, dict) or len(old) > RECORD_MAX:
            raise Refused("%s is not a JSON object: fix or remove it by hand" % path_of(name))
        change(rec)
        rewrite(fd, len(old), (json.dumps(rec, indent=2) + "\n").encode())
    finally:
        os.close(fd)


def init(name, source, base):
    """The new record of session `name`, made before any agent ran: Refused if it exists."""
    if not NAME_RE.fullmatch(name) or (base and not valid_base(base)) or not is_text(source, 1024):
        raise Refused("not a session name, base and source: %s %s %s"
                      % (shown(name), shown(base), shown(source)))
    path_of(name).parent.mkdir(parents=True, exist_ok=True)
    fields = {"name": name, "source": source, "base": base, "branch": "nsight/" + name,
              "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "operator": os.environ.get("USER", "")}
    _write(name, lambda rec: rec.update({k: v for k, v in fields.items() if v}), create=True)


def update(name, **fields):
    """Set each field of session `name`'s record; a field given as None is removed. Each value
    is checked by the rule load() reads it back with, and an alias that is another session's
    name or alias is Refused."""
    for key, value in fields.items():
        if value is None:
            continue
        if key == "alias" and not NAME_RE.fullmatch(value):
            raise Refused("not an alias: %s" % shown(value))
        if key == "backend" and value not in BACKENDS:
            raise Refused("unsupported session backend: %s" % shown(value))
        if key == "mounts":
            if len(value) > MAX_MOUNTS:
                raise Refused("at most %d mounts" % MAX_MOUNTS)
            value[:] = [{"host": check_host_dir(m["host"]),
                         "container": check_container_path(m["container"])} for m in value]
        if key == "integrations" and not all(isinstance(k, str) and INTEGRATION_RE.fullmatch(k)
                                             and isinstance(v, bool) for k, v in value.items()):
            raise Refused("not integration names and flags")
        if key == "notify" and not isinstance(value, bool):
            raise Refused("notify is true or false")
        if key not in ("alias", "backend", "mounts", "integrations", "notify"):
            raise Refused("no writer for the field %s" % shown(key))

    def change(rec):
        for key, value in fields.items():
            if value is None:
                rec.pop(key, None)
            else:
                rec[key] = value
    if fields.get("alias") is None:
        _write(name, change)
        return
    # Under the sessions directory's lock, so two writers cannot both find an alias free.
    fd = os.open(nsight_home() / "sessions", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        alias = fields["alias"]
        if os.path.lexists(sessions_dir() / alias):
            raise Refused("'%s' is already a session's name" % alias)
        owner = alias_owner(alias)
        if owner not in (None, name):
            raise Refused("'%s' is already the alias of session '%s'" % (alias, owner))
        _write(name, change)
    finally:
        os.close(fd)


def session_names():
    """Every session-shaped name with a clone (sessions_dir) or a host record directory
    ($NSIGHT_HOME/sessions), neither followed through a symlink."""
    names = set()
    for root in (sessions_dir(), nsight_home() / "sessions"):
        try:
            names |= {e.name for e in os.scandir(root)
                      if e.is_dir(follow_symlinks=False) and NAME_RE.fullmatch(e.name)}
        except OSError:
            pass
    return names


def alias_owner(alias):
    """The session whose host record has the alias `alias`, read through load() like every
    reader, or None."""
    try:
        names = sorted(e.name for e in os.scandir(nsight_home() / "sessions")
                       if e.is_dir(follow_symlinks=False) and NAME_RE.fullmatch(e.name))
    except OSError:
        return None
    return next((n for n in names if load(n).get("alias") == alias), None)


def load(name, rec=None):
    """The validated record of session `name` (see the module doc)."""
    rec = raw(name) if rec is None else rec
    out = {"name": name}
    if "source" in rec:
        if is_text(rec["source"], 1024):
            out["source_text"] = rec["source"]
        try:
            out["source"] = check_source(rec["source"])
        except Refused as e:
            out["source_error"] = str(e)
    if rec.get("branch") == "nsight/" + name:
        out["branch"] = rec["branch"]
    if valid_base(rec.get("base")):
        out["base"] = rec["base"]
    if isinstance(rec.get("alias"), str) and NAME_RE.fullmatch(rec["alias"]):
        out["alias"] = rec["alias"]
    for key in ("created", "operator"):
        if is_text(rec.get(key), 200):
            out[key] = rec[key]
    mounts, errors = [], []
    for m in (rec.get("mounts") or [])[:MAX_MOUNTS] if isinstance(rec.get("mounts"), list) else []:
        try:
            if not isinstance(m, dict):
                raise Refused("not {host, container}")
            container = check_container_path(m.get("container"))
            mounts.append({"host": check_host_dir(m.get("host")), "container": container})
        except Refused as e:
            errors.append("mount %s: %s" % (shown(m), e))
    if mounts:
        out["mounts"] = mounts
    if errors:
        out["mount_errors"] = errors
    integ = rec.get("integrations")
    if isinstance(integ, dict):
        out["integrations"] = {k: v for k, v in integ.items()
                               if isinstance(k, str) and INTEGRATION_RE.fullmatch(k) and isinstance(v, bool)}
    if isinstance(rec.get("notify"), bool):
        out["notify"] = rec["notify"]
    if "backend" in rec:
        if rec["backend"] in BACKENDS:
            out["backend"] = rec["backend"]
        else:
            out["backend_error"] = "unsupported session backend: %s" % shown(rec["backend"])
    out["limits"], out["limit_errors"] = nsight_pricing.parse_limits(rec.get("limits"))
    return out


def limits(name):
    """The validated limits of session `name`: {} when none."""
    return load(name)["limits"]


def _split_key(key):
    """('max_cycles', None) or ('cost_usd', meter) for a limit key, else Refused."""
    if key == "max_cycles":
        return key, None
    head, _, meter = key.partition(".") if isinstance(key, str) else ("", "", "")
    if head == "cost_usd" and nsight_pricing.METER_RE.fullmatch(meter):
        return head, meter
    raise Refused("not a limit: %s (max_cycles or cost_usd.<meter>)" % shown(key))


def _rewrite(name, change):
    """Apply change(limits dict) to the record's raw `limits`, through the record's one locked,
    in-place writer (_write): a running session has the file mounted read-only, and a rename
    would leave it the old one."""
    def apply(rec):
        lim = rec.get("limits")
        lim = dict(lim) if isinstance(lim, dict) else {}
        change(lim)
        if lim:
            rec["limits"] = lim
        else:
            rec.pop("limits", None)
        if len(json.dumps(rec, indent=2)) + 1 > RECORD_MAX:
            raise Refused("the host record would be over %d bytes" % RECORD_MAX)
    _write(name, apply)


def set_limit(name, key, value):
    """Set limit `key` (max_cycles or cost_usd.<meter>) of session `name`, or raise Refused."""
    head, meter = _split_key(key)
    if head == "max_cycles":
        if not nsight_pricing.valid_cycles(value):
            raise Refused("max_cycles is a whole number >= 1: %s" % shown(value))
    elif not nsight_pricing.valid_cap(value):
        raise Refused("a cost budget is a number from 0 to %g: %s" % (nsight_pricing.MAX_COST_CAP, shown(value)))

    def change(lim):
        if meter is None:
            lim[head] = value
        else:
            caps = lim.get(head)
            lim[head] = dict(caps) if isinstance(caps, dict) else {}
            lim[head][meter] = value
    _rewrite(name, change)


def unset_limit(name, key):
    """Remove limit `key` of session `name` (no error when it is not set), or raise Refused."""
    head, meter = _split_key(key)

    def change(lim):
        if meter is None:
            lim.pop(head, None)
        elif isinstance(lim.get(head), dict):
            lim[head] = {m: v for m, v in lim[head].items() if m != meter}
            if not lim[head]:
                del lim[head]
    _rewrite(name, change)


def field(name, key):
    """One field of load(name) as text for a shell reader: '' when absent or invalid."""
    value = load(name).get(key)
    return value if isinstance(value, str) else ""
