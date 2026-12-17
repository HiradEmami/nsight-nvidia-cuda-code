# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Operator email's configuration: where the operator's mail goes.

The operator's SMTP server, login (when it wants one) and addresses are kept in
~/.nsight/credentials/notify/notify.json (directory 0700, file 0600). Only the host's notify broker
reads it; the agent's container never mounts it, and the recipient is always the one in this
file, never one a request names.

  load(nsight_home)        the validated configuration, or None when there is none
  set_up(nsight_home)      whether `nsight configure notify` has saved one (the file exists)
  status(nsight_home)      the `nsight configure` status row's state, summary and next step
  save(nsight_home, cfg)   write it
  masked(cfg)           the configuration without its password, for showing
  load_presets(dirs)    {name: preset} of the known servers (a preset fills in host, port, security)
  PRESETS               the core's presets; an integration adds more under "notify.presets"

Stdlib only.
"""
import re
import tomllib
from pathlib import Path
import nsight_credential

FILE = "notify.json"
PRESETS = Path(__file__).resolve().parent / "presets"
FIX = "nsight configure notify"
DEFAULT_MAX_MESSAGES = 100
SECURITIES = ("starttls", "ssl", "none")

_HOST = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?")
_ADDRESS = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?")
_NAME = re.compile(r"[a-z][a-z0-9-]{1,31}")
_FROM_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._'-]{0,63}")
_KEYS = {"host", "port", "security", "from", "from_name", "to", "user", "password",
         "max_messages"}


class NotifyConfigError(Exception):
    """A problem the operator can fix; the message says how. It never contains the password."""


def _check(data, where):
    bad = NotifyConfigError("%s is not a usable mail configuration; run '%s'" % (where, FIX))
    if not isinstance(data, dict) or set(data) - _KEYS:
        raise bad
    host, port, security = data.get("host"), data.get("port"), data.get("security")
    if not (isinstance(host, str) and _HOST.fullmatch(host)):
        raise bad
    if not (isinstance(port, int) and not isinstance(port, bool) and 0 < port < 65536):
        raise bad
    if security not in SECURITIES:
        raise bad
    for key in ("from", "to"):
        value = data.get(key)
        if not (isinstance(value, str) and _ADDRESS.fullmatch(value)):
            raise bad
    name = data.get("from_name")
    if name is not None and not (isinstance(name, str) and _FROM_NAME.fullmatch(name)
                                 and name == name.strip()):
        raise NotifyConfigError("%s: the sender name is up to 64 letters, digits, spaces and . _ ' -; "
                                "run '%s --from-name NAME'" % (where, FIX))
    user, password = data.get("user"), data.get("password")
    if (user is None) != (password is None):
        raise bad
    if user is not None:
        if not (isinstance(user, str) and user and isinstance(password, str) and password
                and not any(c in user + password for c in "\r\n\0")):
            raise bad
        if security == "none":
            raise NotifyConfigError(
                "%s names a login on a connection with no encryption; the password would "
                "travel in the clear: use security starttls or ssl ('%s')" % (where, FIX))
    maximum = data.get("max_messages", DEFAULT_MAX_MESSAGES)
    if not (isinstance(maximum, int) and not isinstance(maximum, bool) and 0 < maximum <= 100000):
        raise bad
    out = dict(data)
    out["max_messages"] = maximum
    return out


def save_check(cfg):
    """The configuration as save() would store it (with its defaults), or NotifyConfigError."""
    return _check(cfg, "the mail configuration")


def load(nsight_home):
    """The configuration in NSIGHT_HOME/credentials/notify/notify.json, or None when there is none."""
    data = nsight_credential.read(nsight_home, "notify", FILE, NotifyConfigError, FIX)
    if data is None:
        return None
    return _check(data, str(Path(nsight_home) / "credentials" / "notify" / FILE))


def set_up(nsight_home):
    """Whether a configuration is saved: what the session record says of operator email. Its
    validity is found out when it is used."""
    return (Path(nsight_home) / "credentials" / "notify" / FILE).is_file()


def status(nsight_home):
    """{state, summary, next} for the status view, from the saved settings alone: no
    connection to the mail server."""
    try:
        cfg = load(nsight_home)
    except NotifyConfigError as e:
        return {"state": "broken", "summary": str(e).split("; run", 1)[0], "next": FIX}
    if cfg is None:
        return {"state": "unset", "summary": "no mail server saved", "next": FIX}
    return {"state": "ok", "summary": "%s -> %s" % (cfg["host"], cfg["to"]), "next": ""}


def save(nsight_home, cfg):
    """Write the configuration (private), after checking it."""
    cfg = _check(cfg, "the mail configuration")
    nsight_credential.write(nsight_home, "notify", FILE, cfg)


def masked(cfg):
    """The configuration as it may be shown: the password is only said to be set."""
    out = dict(cfg)
    if "password" in out:
        out["password"] = "(set)"
    return out


def load_presets(dirs, problems=None):
    """{name: {description, host, port, security}} from the *.toml files of `dirs`; the first
    directory to hold a name wins. A bad file is added to `problems` (when given) and skipped."""
    found = {}
    for d in dirs:
        try:
            files = sorted(Path(d).glob("*.toml"))
        except OSError:
            continue
        for f in files:
            name = f.stem
            if name in found:
                continue
            try:
                if not _NAME.fullmatch(name):
                    raise ValueError("the file name is not a plain preset name")
                data = tomllib.loads(f.read_text())
                if set(data) - {"description", "host", "port", "security"}:
                    raise ValueError("unknown keys: %s" % ", ".join(sorted(
                        set(data) - {"description", "host", "port", "security"})))
                if not isinstance(data.get("description"), str):
                    raise ValueError("a description is required")
                _check({"host": data.get("host"), "port": data.get("port"),
                        "security": data.get("security"), "from": "a@b.c", "to": "a@b.c"}, f.name)
            except (OSError, ValueError, tomllib.TOMLDecodeError, NotifyConfigError) as e:
                if problems is not None:
                    problems.append("%s: %s" % (f, e))
                continue
            found[name] = data
    return found
