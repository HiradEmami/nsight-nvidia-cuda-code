# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""What the host asks integrations about a session's work, reading the agent's `.nsight/`, and the
session's goal.

The clone is the agent's: nothing here is read through a link, a FIFO or a device (nsight_safefs walks
it one directory fd at a time), and an integration's answers are cleaned of control characters
before they reach a terminal. An integration answers through its `[agent] session_view` module:

  external_spend(view)  -> {"label": str, "usd": number, "detail": str, "estimate": bool} or None
                           spend outside the agent's own tokens, for `nsight-summary`; "estimate"
                           (optional, default false) when the amount is not complete
  live_work(view)       -> [str]   one line per piece of work still going, for `nsight session rm`

`view` is a View of the clone's `.nsight/` directory. `external_spend(found, clone)` keeps an answer
whose usd is a finite amount >= 0 (at most nsight_pricing.MAX_COST_CAP) and adds the integration's
name as "integration". A module that is broken, or answers with
something else, adds nothing. `goal(clone)` is the `GOAL:` line of .nsight/goal.md. Stdlib only.
"""
import os
import re
from pathlib import Path

import nsight_integrations
import nsight_pricing
import nsight_safefs as fs

READ_MAX = 1 << 20
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class View:
    """A read-only view of CLONE/.nsight for integrations; every path is relative to .nsight and
    stays inside it. Close it when done."""

    def __init__(self, clone):
        self._root = fs.open_root(clone)

    def close(self):
        try:
            os.close(self._root)
        except OSError:
            pass

    @staticmethod
    def _parts(rel):
        p = Path(rel)
        if not rel or p.is_absolute() or ".." in p.parts:
            raise ValueError("not a path inside .nsight: %r" % (rel,))
        return tuple(x for x in p.parts if x != ".")

    def _dir(self, parts):
        return fs.walk_dir(self._root, (".nsight",) + parts)

    def list_dir(self, rel):
        """The sorted names in .nsight/REL, or [] when it is absent or not a plain directory."""
        try:
            fd = self._dir(self._parts(rel))
        except ValueError:
            return []
        try:
            return sorted(os.listdir(fd))
        except OSError:
            return []
        finally:
            os.close(fd)

    def read(self, rel, limit=READ_MAX):
        """Up to LIMIT bytes of the regular file .nsight/REL, or None."""
        try:
            return fs.read_small(self._root, "/".join((".nsight",) + self._parts(rel)), min(limit, READ_MAX))
        except ValueError:
            return None

    def exists(self, rel):
        """True when .nsight/REL is a regular file (not a link)."""
        try:
            return fs.lstat_entry(self._root, "/".join((".nsight",) + self._parts(rel)))[0] == "file"
        except ValueError:
            return False


def clean(text):
    """TEXT as one line without control characters."""
    return _CONTROL.sub("", text)


def discover(libexec):
    """The installed integrations, checked for their agent files: the session views are
    installed on the host and baked into the agent image alike."""
    return nsight_integrations.discover(nsight_integrations.default_roots(libexec), side="agent")


def _each(found, clone):
    """(name, module, view) for each integration with a usable session view."""
    view = View(clone)
    try:
        for name, path in found.session_views():
            try:
                yield name, nsight_integrations.load_module(path, name), view
            except Exception:
                continue
    finally:
        view.close()


def external_spend(found, clone):
    out = []
    for name, module, view in _each(found, clone):
        try:
            answer = module.external_spend(view)
        except Exception:
            continue
        if (isinstance(answer, dict) and isinstance(answer.get("label"), str)
                and isinstance(answer.get("detail", ""), str) and nsight_pricing.amount(answer.get("usd"))):
            out.append({"label": clean(answer["label"]),
                        "usd": min(float(answer["usd"]), nsight_pricing.MAX_COST_CAP),
                        "detail": clean(answer.get("detail", "")), "integration": name,
                        "estimate": answer.get("estimate") is True})
    return out


def live_work(found, clone):
    out = []
    for name, module, view in _each(found, clone):
        try:
            answer = module.live_work(view)
        except Exception:
            continue
        if isinstance(answer, list):
            out += [line for line in (clean(x.split("\n")[0]) for x in answer if isinstance(x, str)) if line]
    return out


def goal(clone):
    """The `GOAL:` line of CLONE/.nsight/goal.md, or None."""
    try:
        view = View(clone)
    except ValueError:
        return None
    try:
        data = view.read("goal.md", 1 << 16)
    finally:
        view.close()
    for line in (data or b"").decode(errors="replace").splitlines():
        line = line.strip()
        if line.startswith("GOAL:"):
            return line[5:].strip() or None
    return None
