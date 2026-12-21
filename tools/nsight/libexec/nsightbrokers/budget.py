# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A broker's cost ledger and its admission against the operator's cap, in US dollars.

state_dir/budget.json is {"spent": usd}: what was spent. This object is its only writer; it is
written atomically (a temp file renamed over it) and read once, when the object is made, so a
restarted broker keeps what it knew. A ledger that holds other keys beside "spent" is read for
"spent" alone; an unreadable or garbled one starts at 0: a broker never fails to start over it.

  check()      admit a job: declined (OverBudget) once what was spent has reached the cap; no
               cap (None) admits everything, a cap of 0 nothing. A job admitted under the cap
               runs to its end, so spend can pass the cap by what that job costs. A declined
               check hands the reading to `publish` again, so a reading whose publish failed
               reaches its readers at the next job asked for.
  charge(usd)  spend, already made (a finished job, or spend outside a job): never declined
  reading()    {"unit", "spent", "cap", "coverage", "as_of"}

The cap is asked for at every check, so a cap the operator raises applies without a restart.
Every charge hands the new reading to `publish`; a publish that fails changes nothing here. A
charge whose ledger cannot be written (OSError) is undone in memory and its error raised: what
this object holds is always what the ledger on disk says.

A metered substrate's broker takes meter(...): a Budget whose cap is the operator's in the
session's host record (HostCap: host.json's limits.cost_usd.<name>) and whose readings go to
meters/<name>.json beside that record (Publisher), where the agent reads them at .nsight/meters.
The substrate only says what each phase cost (PhaseResult.cost_usd) and what a job a dead
broker left is charged (unfinished_cost).
"""
import json
import math
import os
import threading
import time
from pathlib import Path

import nsight_credential
import nsight_hostrec

from .wire import OverBudget

LEDGER = "budget.json"


def _amount(usd):
    """A dollar amount as a float: a finite number, not negative (ValueError otherwise)."""
    if isinstance(usd, bool) or not isinstance(usd, (int, float)):
        raise ValueError("an amount is a number of dollars: %r" % (usd,))
    usd = float(usd)
    if not math.isfinite(usd) or usd < 0:
        raise ValueError("an amount is a finite number of dollars, not negative: %r" % (usd,))
    return usd


class Budget:
    def __init__(self, state_dir, cap, publish=lambda reading: None):
        self.path = Path(state_dir) / LEDGER
        self.cap, self.publish = cap, publish
        self.lock = threading.Lock()
        self.spent = self._load()

    def _load(self):
        try:
            return _amount(json.loads(self.path.read_text())["spent"])
        except (OSError, ValueError, TypeError, KeyError):
            return 0.0

    def _save(self):
        nsight_credential.write_atomic(self.path, json.dumps({"spent": self.spent}, indent=2,
                                                          sort_keys=True), 0o600)

    def _reading(self, cap):
        return {"unit": "usd", "spent": self.spent, "cap": cap, "coverage": "complete",
                "as_of": time.time()}

    def _publish(self, cap):
        """Hand the reading, with the cap `cap()` gives, to `publish`; never raises."""
        try:
            self.publish(self._reading(cap()))
        except Exception:
            pass  # whoever reads it reads it later; the ledger itself is written

    def check(self):
        with self.lock:
            cap = self.cap()
            if cap is not None and self.spent >= cap:
                self._publish(lambda: cap)
                raise OverBudget(self.spent, cap)

    def charge(self, usd):
        usd = _amount(usd)
        with self.lock:
            spent = self.spent
            self.spent += usd
            try:
                self._save()
            except OSError:  # the write failed: nothing of the charge is kept
                self.spent = spent
                raise
            self._publish(self.cap)

    def reading(self):
        with self.lock:
            return self._reading(self.cap())


def _quietly(note):
    """note(text), never raising for a log that cannot be written."""
    def say(text):
        try:
            note(text)
        except OSError:
            pass
    return say


class HostCap:
    """The operator's cap, in USD, for meter `name` of session `session`: limits.cost_usd.<name>
    in the host record `host_json`, read at every call; None (unmetered) when the record sets
    none. A record that cannot be read, or whose cap (or what holds it) is not valid, keeps the
    last good cap, None when there was none: a typo never lifts a cap. Such a problem is noted
    once, and again when it changes or clears. Never raises."""

    def __init__(self, host_json, session, name, note):
        self.host_json, self.session, self.name = Path(host_json), session, name
        self.note = _quietly(note)
        self.lock = threading.Lock()
        self.good, self.problem = None, None

    def __call__(self):
        with self.lock:
            try:
                cap, problem = self.read()
            except Exception as e:
                cap, problem = None, "%s: %s" % (type(e).__name__, e)
            if problem is None:
                self.good = cap
                if self.problem is not None:
                    self.problem = None
                    self.note("the cost budget for this session is read from the host record "
                              "again: %s" % ("none, the session is unmetered" if cap is None
                                             else "$%.2f" % cap))
                return cap
            if problem != self.problem:
                self.problem = problem
                self.note("the cost budget for this session could not be read from the host "
                          "record: %s; %s" % (problem, "the session is unmetered"
                                              if self.good is None
                                              else "using the last good cap $%.2f" % self.good))
            return self.good

    def read(self):
        """(the cap or None, None) when the record is read and the cap is valid or genuinely
        absent; (None, the problem) when the record cannot be read or the cap is not valid."""
        try:
            meta = json.loads(self.host_json.read_text())  # nsight-lint: ok validated just below
        except (OSError, ValueError) as e:
            return None, "%s: %s" % (type(e).__name__, e)
        if not isinstance(meta, dict):
            return None, "it is not a JSON object"
        lim = meta.get("limits")
        caps = lim.get("cost_usd") if isinstance(lim, dict) else None
        set_here = "limits" in meta and (
            not isinstance(lim, dict)
            or ("cost_usd" in lim and (not isinstance(caps, dict) or self.name in caps)))
        rec = nsight_hostrec.load(self.session, rec=meta)
        cap = rec["limits"].get("cost_usd", {}).get(self.name)
        if cap is None and set_here:
            errors = [e for e in rec.get("limit_errors", [])
                      if e.startswith(("limits: not an object", "limits.cost_usd: not an object",
                                       "limits.cost_usd.%s:" % self.name))]
            return None, "; ".join(errors) or "its limits are not valid"
        return cap, None


class Publisher:
    """Writes each reading, with `meter` and `essential`, to <meters>/<name>.json: a temp file
    in that directory renamed into place, so a reader sees one whole reading or the one before.
    The directory is the launcher's to make (it mounts it read-only into the agent's pod); it is
    opened without following a symlink, and every name in it is taken relative to it. Best
    effort: a reading that cannot be written is dropped, each distinct problem noted once (at
    most 32), and nothing is raised. Called with the budget's lock held."""

    def __init__(self, meters, name, essential, note):
        self.meters, self.name, self.essential = Path(meters), name, essential
        self.note = _quietly(note)
        self.problems = set()

    def __call__(self, reading):
        try:
            self.write(json.dumps(dict(reading, meter=self.name, essential=self.essential),
                                  sort_keys=True).encode())
        except Exception as e:
            problem = "%s: %s" % (type(e).__name__, e)
            if problem not in self.problems and len(self.problems) < 32:
                self.problems.add(problem)
                self.note("cannot publish the cost reading: %s" % problem)

    def write(self, data):
        name = "%s.json" % self.name
        tmp = ".%s.%d.%d.tmp" % (name, os.getpid(), threading.get_ident())
        dfd = os.open(self.meters, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600,
                         dir_fd=dfd)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
            except BaseException:
                try:
                    os.unlink(tmp, dir_fd=dfd)
                except OSError:
                    pass
                raise
        finally:
            os.close(dfd)


def meter(state_dir, host_json, session, name, essential=True, note=lambda text: None):
    """The Budget of a metered substrate's broker: its ledger in state_dir, the operator's cap
    from the host record `host_json` (HostCap), its readings published to meters/<name>.json
    beside that record (Publisher), the first one at once, so the agent sees it before the
    first change."""
    budget = Budget(state_dir, HostCap(host_json, session, name, note),
                    Publisher(Path(host_json).parent / "meters", name, essential, note))
    budget.publish(budget.reading())
    return budget
