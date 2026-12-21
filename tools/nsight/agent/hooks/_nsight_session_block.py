# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The `session config` block a role starts with, which inject-session-config hands it and
post-compact-inject hands the orchestrator again after a compaction: .nsight/session.yaml,
the environment image with what a job gets on the pinned substrate, whether the operator set up
operator email and which integrations on this host, the substrates nsight-run can pin, and the
operator's notes files.
"""
import json
import re
from pathlib import Path

import _nsight_knowledge
import _nsight_limits
import _nsight_session_config

try:
    import nsight_jobs  # from the directory _nsight_session_config puts on sys.path
except ImportError:
    nsight_jobs = None


def substrates(set_up=None):
    """The substrates `nsight-run pin --kind` takes, one line each: each installed
    integration's with its descriptor's hint, limited to those the host set up (SET_UP, the
    session record's `integrations`; every installed one when the host recorded none)."""
    header = ['substrates (nsight-run pin --kind <kind> <gpu>):']
    lines = []
    found = _nsight_session_config.installed()
    if found is None:
        return header + lines
    for item in found.integrations:
        if not item.substrate:
            continue
        if isinstance(set_up, dict) and set_up.get(item.name) is False:
            continue
        lines.append('  %s: %s' % (item.substrate.kind, item.substrate.hint or '(no description)'))
    if not lines and isinstance(set_up, dict):
        lines.append('  (none is set up on this host: the operator runs `nsight configure` for one)')
    return header + lines


def described(env):
    return 'job environment image %s' % env.get('reference', '(none recorded)')


def notify_line(value):
    """Whether operator email is set up, as the operator's host recorded it at launch."""
    return 'notify (operator email, set up by the operator on this host): %s' % (
        'true' if value is True else 'false')


def integrations(found):
    """The optional integrations, as the operator's host recorded them at launch."""
    if not isinstance(found, dict):
        return 'integrations: not recorded (none set up)'
    return ('integrations (set up by the operator on this host; one that fails when used '
            'reports why):' + ''.join('\n  %s: %s' % (k, 'true' if found[k] else 'false')
                                      for k in sorted(found)))


def jobs_line(root, env):
    """What every nsight-run job gets on the pinned substrate, as one paragraph."""
    if nsight_jobs is None:
        return ''
    try:
        kind = _nsight_session_config.read_config(root).get('substrate.kind')
    except _nsight_session_config.ConfigError:
        return ''
    if not kind:
        return ''
    limit = "the substrate's (`nsight-run describe` shows it)"
    key = env.get('tools') or ''
    m = re.match(r'nsys-([\d.]+)-ncu-([\d.]+)-ccache-([\d.]+)$', key)
    tools = ("Nsight AI Agent's tools bundle beside it at %s (Nsight Systems %s, Nsight Compute %s, ccache "
             "%s), first on PATH" % ((nsight_jobs.TOOLS_PATH,) + m.groups()) if m else
             "Nsight AI Agent's tools bundle beside it at %s (Nsight Systems, Nsight Compute, ccache), first "
             "on PATH" % nsight_jobs.TOOLS_PATH)
    return ('jobs on %s: every nsight-run job runs in the job environment, %s, with %s; time '
            'limit %s per job; each tree is built once and its build kept between jobs.'
            % (kind, env.get('reference', 'the job environment'), tools, limit))


def notes_line(root):
    """The operator's notes files (NOTES_DIR) every role reads before it acts, or ''."""
    d = Path(root) / _nsight_session_config.NOTES_DIR
    try:
        names = sorted(p.name for p in d.iterdir() if p.is_file() and not p.is_symlink())
    except OSError:
        return ''
    if not names:
        return ''
    return ("the operator's notes (read each before you act; they hold for every role): "
            + ', '.join('%s/%s' % (_nsight_session_config.NOTES_DIR, n) for n in names))


def config_block(root, names):
    """The block of the .nsight/ files `names` under `root`: a missing file is named as missing,
    an unreadable one is left out."""
    parts = []
    set_up = None
    for name in names:
        try:
            raw = _nsight_session_config.read_file(root, '.nsight/' + name)
        except (_nsight_session_config.ConfigError, OSError):
            continue
        if raw is None:
            parts.append('.nsight/%s: not written yet' % name)
            continue
        text = raw.decode(errors='replace').strip()
        if name == 'host.json':
            # Only notify and the integrations: the operator's limits are never shown to a role
            # (nsight-frontier's banners and guard-cost-dispatch hold the loop at them, and only
            # propose is told of the cycle limit, in its last stretch).
            rec = _nsight_limits.host_record(root)
            if rec is None:
                continue
            found = rec.get('integrations')
            set_up = found
            text = '%s\n%s' % (notify_line(rec.get('notify')), integrations(found))
        elif name == 'environment.json':
            try:
                env = json.loads(text)
                text = described(env)
                line = jobs_line(root, env)
                if line:
                    text += '\n' + line
            except (ValueError, AttributeError):
                pass
        parts.append('.nsight/%s:\n%s' % (name, text))
    parts.append('\n'.join(substrates(set_up)))
    notes = notes_line(root)
    if notes:
        parts.append(notes)
    return _nsight_knowledge.framed('session config', 'the substrate, commands, constraints, environment and '
                  'integrations this session runs on, as they stood when you started; read a '
                  'file again only after a change you know of', '\n\n'.join(parts))
