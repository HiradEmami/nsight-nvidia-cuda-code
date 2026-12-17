# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""What `nsight configure` shows: one row per thing that can be set up, grouped as the host, the
model providers, the GPU substrates and the services, and a line that says whether a session can
be created.

The core's own rows (the host, claude, codex, notify) are made here. Every other row is an integration's:
the executable its descriptor names under `[status] run` prints one JSON object (see
nsight_integrations), so the core never reads an integration's files. A status that fails shows as a
broken row; it never stops the view. Stdlib only.
"""
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import nsight_environment
import nsight_integrations
import nsight_podman

GROUPS = ("Host", "Model providers", "GPU substrates", "Services")
STATES = ("ok", "unset", "broken", "unavailable")
STATE_WORDS = {"ok": "ok", "unset": "not set", "broken": "broken", "unavailable": "unavailable"}
LINE_MAX = 200
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


@dataclass(frozen=True)
class Row:
    group: str
    name: str
    state: str
    summary: str
    next: str
    change: str = ""  # the command that changes this once it is set up


def _line(text):
    return _CONTROL.sub(" ", text).strip()[:LINE_MAX]


def _failed(why):
    return {"state": "broken", "summary": _line("status failed (%s)" % why), "next": ""}


def run_status(path, nsight_home, timeout=15, runner=subprocess.run):
    """What the status executable at PATH says, as a dict with state, summary and next. It reads
    files and local facts; nothing here asks a service. Whatever goes wrong with it (exit without
    an answer, a hang, bad JSON, a state not in STATES) is a broken answer, never an exception."""
    cmd = [str(path)]
    env = dict(nsight_integrations.host_env(), NSIGHT_HOME=str(nsight_home))
    try:
        proc = runner(cmd, capture_output=True, text=True, errors="replace", timeout=timeout,
                      env=env, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return _failed("no answer in %ds" % timeout)
    except OSError as e:
        return _failed(e.strerror or "cannot run")
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        stderr = _line((proc.stderr or "").strip().splitlines()[0]) if (proc.stderr or "").strip() \
            else ""
        return _failed(stderr or "exit %d, no JSON" % proc.returncode)
    if (not isinstance(data, dict) or data.get("state") not in STATES
            or not isinstance(data.get("summary"), str) or not data["summary"].strip()
            or not isinstance(data.get("next", ""), str)):
        return _failed("not a status answer")
    return {"state": data["state"], "summary": _line(data["summary"]),
            "next": _line(data.get("next", ""))}


def provider_rows(nsight_home):
    """claude and codex: unset until chosen, broken when the choice or its credential cannot be
    used, else ok."""
    import nsight_provider
    rows = []
    for agent in nsight_provider.AGENTS:
        fix = "nsight configure %s" % agent
        try:
            if nsight_provider.load_selection(agent, nsight_home) is None:
                rows.append(Row("Model providers", agent, "unset", "", fix, fix))
                continue
            r = nsight_provider.resolve(agent, nsight_home)
        except nsight_provider.ProviderError as e:
            summary = str(e).split("; run", 1)[0]
            rows.append(Row("Model providers", agent, "broken", _line(summary), fix, fix))
            continue
        rows.append(Row("Model providers", agent, "ok",
                        "%s / %s" % (r.preset.name, r.credential_kind), "", fix))
    return rows


def notify_rows(nsight_home):
    """notify, a service: operator email, from its saved settings (nsight_notify.config.status)."""
    from nsight_notify import config
    a = config.status(nsight_home)
    return [Row("Services", "notify", a["state"], _line(a["summary"]), _line(a["next"]),
                config.FIX)]


def _ask(runner, cmd):
    try:
        return runner(cmd, capture_output=True, text=True, timeout=15).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _pod_probe(podman, runner, image):
    """None when podman starts a pod made as a session's is (nsight-agent-flags pod) and, when
    `image` is built, a container in it started as the agent's is (--init, nsight-agent-flags
    container), else podman's last line. Both need what a distro may install with podman only as
    a recommendation: catatonit (the pod's infra container, and the agent's --init from the host;
    the infra container may use a pause image built while catatonit was installed), uidmap, and
    slirp4netns or pasta. The pod is removed either way."""
    name = "nsight-configure-check-%d" % os.getpid()

    def step(cmd):
        try:
            r = runner(cmd, capture_output=True, text=True, errors="replace", timeout=60)
        except (OSError, subprocess.SubprocessError) as e:
            return str(e)
        if r.returncode != 0:
            lines = (r.stderr or "").strip().splitlines()
            return lines[-1] if lines else "exit %d" % r.returncode
        return None
    try:
        pod = nsight_podman.agent_flags("pod")
        failed = (step([podman, "pod", "create", "--name", name, *pod])
                  or step([podman, "pod", "start", name]))
        if failed or not _ask(runner, [podman, "image", "exists", image]):
            return failed
        return step([podman, "run", "--rm", "--pod", name, "--init",
                     *nsight_podman.agent_flags("container"), "--entrypoint", "true", image])
    finally:
        try:
            runner([podman, "pod", "rm", "-f", name], capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            pass


def host_rows(nsight_home, which=shutil.which, runner=subprocess.run, platform=sys.platform):
    """podman installed and answering, a session pod it starts, the two images, the tools
    bundle. Only macOS runs podman in a machine that can be started."""
    podman = which("podman")
    rows = []
    if not podman:
        rows.append(Row("Host", "podman", "broken", "not installed", "make deps"))
        rows.append(Row("Host", "images", "broken", "podman is unavailable", "make install"))
    else:
        try:
            version = runner([podman, "--version"], capture_output=True, text=True,
                             errors="replace", timeout=15).stdout.strip().splitlines()[0]
        except (OSError, subprocess.SubprocessError, IndexError):
            version = "podman"
        running = _ask(runner, [podman, "info"])
        too_old = nsight_podman.problem(version)
        if running and too_old:
            rows.append(Row("Host", "podman", "broken", _line(too_old), ""))
        elif running:
            rows.append(Row("Host", "podman", "ok", _line(version), ""))
        else:
            start = "podman machine start" if platform == "darwin" else ""
            rows.append(Row("Host", "podman", "broken", "not running", start))
        images = (nsight_podman.agent_flags("image", "agent")[0],
                  nsight_podman.agent_flags("image", "proxy")[0])
        failed = (_pod_probe(podman, runner, images[0]) if running and not too_old
                  else "podman is not running")
        if too_old and running:
            rows.append(Row("Host", "session pod", "broken", "not tried: podman is too old", ""))
        elif failed is None:
            rows.append(Row("Host", "session pod", "ok", "podman starts one", ""))
        elif not running:
            rows.append(Row("Host", "session pod", "broken", failed, start))
        else:
            rows.append(Row("Host", "session pod", "broken",
                            _line("podman cannot start one: " + failed),
                            "" if platform == "darwin" else "make deps"))
        missing = [i for i in images if running and not _ask(runner, [podman, "image", "exists", i])]
        if not running:
            rows.append(Row("Host", "images", "broken", "podman is not running", start))
        elif missing:
            rows.append(Row("Host", "images", "broken", "missing: " + ", ".join(missing),
                            "make build"))
        else:
            rows.append(Row("Host", "images", "ok", ", ".join(images), ""))
    if nsight_environment.current_tools(nsight_home):
        rows.append(Row("Host", "tools bundle", "ok", "built", ""))
    else:
        rows.append(Row("Host", "tools bundle", "unset", "not built", "make build"))
    return rows


def integration_rows(found, nsight_home):
    """One row per integration that reports a status or names a marker file. A substrate is a
    GPU substrate, anything else a service."""
    rows = []
    for item in found.integrations:
        cfg = item.configure
        marker = cfg.configured if cfg else ""
        if not (item.status or marker):
            continue
        change = "nsight configure %s" % cfg.command if cfg else ""
        if item.status:
            a = run_status(item.status, nsight_home)
            nxt = a["next"] or (change if a["state"] in ("unset", "broken") else "")
            state, summary = a["state"], a["summary"]
        elif os.path.isfile(os.path.join(str(nsight_home), marker)):
            state, summary, nxt = "ok", "saved", ""
        else:
            state, summary, nxt = "unset", "", change
        rows.append(Row("GPU substrates" if item.substrate else "Services",
                        cfg.command if cfg else item.name, state, summary, nxt, change))
    return rows


def set_up(found, nsight_home, runner=subprocess.run):
    """[(name, bool)]: whether each integration is set up on this host, for the session record.
    An integration that names a setup marker is set up when `nsight configure` has written it
    (nothing more is asked of it); one with no marker, a host's own hardware, is set up when its
    offline status says ok. One that does neither is not listed."""
    out = []
    for item in found.integrations:
        marker = item.configure.configured if item.configure else ""
        if marker:
            out.append((item.name, os.path.isfile(os.path.join(str(nsight_home), marker))))
        elif item.status:
            out.append((item.name, run_status(item.status, nsight_home, runner=runner)["state"] == "ok"))
    return out


def collect(found, nsight_home, which=shutil.which, runner=subprocess.run):
    """Every row, in group order and by name within a group (the host's in the order checked)."""
    rows = (host_rows(nsight_home, which, runner) + provider_rows(nsight_home)
            + notify_rows(nsight_home) + integration_rows(found, nsight_home))
    return sorted(rows, key=lambda r: (GROUPS.index(r.group),
                                       "" if r.group == "Host" else r.name))


def readiness(rows):
    """(ready, text): a session can be created when the host is ok and a provider and a GPU
    substrate are. Not ready names the first thing missing and, when a row has one, the command
    that fixes it."""
    def ok(group):
        return [r for r in rows if r.group == group and r.state == "ok"]

    def fix(group):
        return next((r.next for r in rows if r.group == group and r.state != "ok" and r.next), "")

    bad_host = next((r for r in rows if r.group == "Host" and r.state != "ok"), None)
    providers, substrates = ok("Model providers"), ok("GPU substrates")
    if bad_host:
        why, nxt = "%s is not ok" % bad_host.name, bad_host.next
    elif not providers:
        why, nxt = "no model provider", fix("Model providers")
    elif not substrates:
        why, nxt = "no GPU substrate", fix("GPU substrates")
    else:
        return True, "Ready: %s sessions on %s." % (", ".join(r.name for r in providers),
                                                    ", ".join(r.name for r in substrates))
    return False, "Not ready: %s.%s" % (why, " Next: " + nxt if nxt else "")


def _heading(group, rows):
    """The group's name and where it stands: the host is ready or needs attention; the others
    name what is configured, or say none is. Services are optional."""
    if group == "Host":
        return "Host: " + ("ready" if all(r.state == "ok" for r in rows) else "needs attention")
    done = ", ".join(r.name for r in rows if r.state == "ok") or "none configured"
    return "%s: %s%s" % (group, "optional, " if group == "Services" else "", done)


def _detail(r):
    if r.state == "ok":
        return r.summary
    if r.state == "unset":
        return r.next or r.summary
    if r.state == "broken":
        return r.summary + (" -- fix: " + r.next if r.next else "")
    return r.summary


def render(rows, ready_text):
    """The view: a heading per non-empty group that says where the group stands, a row per
    line (name, state word, detail), the readiness line, then one line on changing. The state is
    a word; nothing depends on color."""
    width = max((len(r.name) for r in rows), default=0)
    blocks = []
    for group in GROUPS:
        group_rows = [r for r in rows if r.group == group]
        if group_rows:
            lines = ["  %-*s  %-11s  %s" % (width, r.name, STATE_WORDS[r.state], _detail(r)) for r in group_rows]
            blocks.append("\n".join([_heading(group, group_rows)] + [l.rstrip() for l in lines]))
    hint = "Change a setting: nsight configure <name>."
    return "\n\n".join(blocks + [ready_text, hint]) + "\n"


def to_json(rows, ready, text):
    return json.dumps({"ready": ready, "text": text, "rows": [
        {"group": r.group, "name": r.name, "state": r.state, "summary": r.summary,
         "next": r.next, "change": r.change} for r in rows]}, indent=2)
