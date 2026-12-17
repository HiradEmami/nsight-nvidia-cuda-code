# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The operator's limits and the session's spend, as the hooks read them.

The host record's limits (host_limits) and email setting (notify_enabled), the meters' readings
and the inference meter, the essential meters over their budget (over_cap), and the COST BUDGET
REACHED and CYCLE LIMIT REACHED banners (limit_banners). Every reader fails open: a record it
cannot read reads as no limit. The rules of a limit and of a meter's reading are nsight_pricing's,
which the host applies too.
"""
import json
import os
from pathlib import Path

import _nsight_fold
import _nsight_session_config  # also puts nsight_pricing's directory on sys.path
import nsight_pricing


# ── the operator's limits ────────────────────────────────────────────────────
# The host record ($NSIGHT_HOME/sessions/<name>/host.json) is mounted read-only at
# <clone>/.nsight/host.json. Its `limits` are validated by nsight_pricing.parse_limits, as on the host.

HOST_RECORD_MAX = 64 << 10


def _root(root):
    return Path(root if root is not None else _nsight_fold.git_root())


def _read_json(root, rel, limit):
    """The JSON object in <root or git_root()>/<rel> (_nsight_session_config.read_file: a regular
    file of at most `limit` bytes, no symlink followed), or None: absent, not plain, oversized,
    or not a JSON object. Never raises."""
    try:
        data = _nsight_session_config.read_file(_root(root), rel, limit)
        doc = json.loads(data) if data is not None else None
    except Exception:
        return None
    return doc if isinstance(doc, dict) else None


def host_record(root=None):
    """The JSON object in <root or git_root()>/.nsight/host.json (_read_json, within
    HOST_RECORD_MAX); None otherwise."""
    return _read_json(root, '.nsight/host.json', HOST_RECORD_MAX)


def host_limits(root=None):
    """The operator's limits from the host record (host_record), the valid part
    nsight_pricing.parse_limits keeps. {} on any problem: an absent, unreadable, oversized or
    malformed record reads as no limits."""
    try:
        rec = host_record(root)
        return nsight_pricing.parse_limits(rec.get('limits'))[0] if rec else {}
    except Exception:
        return {}


# ── the meters' readings ─────────────────────────────────────────────────────
# Each broker writes its cost reading to $NSIGHT_HOME/sessions/<name>/meters/<meter>.json on the
# host, renamed into place; the directory is mounted read-only at <clone>/.nsight/meters. A
# reading counts when nsight_pricing.valid_reading accepts it.

METER_READING_MAX = 16 << 10
MAX_METERS = 16


def meter_readings(root=None):
    """{meter: reading} from <root or git_root()>/.nsight/meters/*.json, at most MAX_METERS files.
    A file that is not a regular file (_read_json), is oversized, or is not a valid reading
    whose meter is its own name is skipped; {} when the directory is absent or unreadable.
    Never raises."""
    out = {}
    try:
        dfd = os.open(_root(root) / '.nsight' / 'meters', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            names = sorted(n for n in os.listdir(dfd) if n.endswith('.json'))[:MAX_METERS]
        finally:
            os.close(dfd)
    except Exception:
        names = []
    for entry in names:
        reading = _read_json(root, '.nsight/meters/' + entry, METER_READING_MAX)
        if nsight_pricing.valid_reading(entry[:-len('.json')], reading):
            out[reading['meter']] = reading
    reading = inference_reading(root)
    if reading is not None:
        out['inference'] = reading
    return out


# ── the inference meter ──────────────────────────────────────────────────────
# The core's own meter. The session's credential proxy counts the tokens of the model responses
# it relays into <clone>/.nsight/meters/inference/counts.json, and the provider preset's list prices
# sit in <clone>/.nsight/prices.json; the host writes both and the agent reads them read-only. The
# reading is their product, priced at read time by nsight_pricing.

INFERENCE_FILE_MAX = 64 << 10


def _read_nsight_file(root, *parts):
    """The JSON object in <root or git_root()>/.nsight/<parts...> (_read_json, within
    INFERENCE_FILE_MAX) whose `version` is exactly 1, or None."""
    doc = _read_json(root, '/'.join(('.nsight',) + parts), INFERENCE_FILE_MAX)
    if doc is None or type(doc.get('version')) is not int or doc['version'] != 1:
        return None
    return doc


def _read_counts(root):
    """The proxy's counters file, or None when it is absent or malformed."""
    doc = _read_nsight_file(root, 'meters', 'inference', 'counts.json')
    return doc if doc is not None and isinstance(doc.get('models'), dict) else None


def inference_reading(root=None):
    """The inference meter's reading for the session at <root or git_root()>: {"meter":
    "inference", "essential": True, "unit": "usd", "spent", "cap": None, "coverage", "as_of"},
    with spent, coverage and as_of as nsight_pricing.price_counts prices the two files. The cap is
    the host record's (over_cap), never the reading's. None when either file is absent, not a
    regular file, oversized or malformed. Never raises."""
    try:
        counts = _read_counts(root)
        prices = _read_nsight_file(root, 'prices.json')
        if counts is None or prices is None:
            return None
        priced = nsight_pricing.price_counts(counts, prices)
        if priced is None:
            return None
        return {'meter': 'inference', 'essential': True, 'unit': 'usd',
                'spent': priced['spent'], 'cap': None,
                'coverage': priced['coverage'], 'as_of': priced['as_of']}
    except Exception:
        return None


def inference_no_cost_reported(root=None):
    """True when the session's preset reports its cost (.nsight/prices.json `cost` is "reported"),
    its proxy counted responses, and none carried a cost. False on anything else. Never raises."""
    try:
        prices = _read_nsight_file(root, 'prices.json')
        if prices is None or prices.get('cost') != 'reported':
            return False
        counts = _read_counts(root)
        if counts is None:
            return False

        def total(key):
            return sum(m[key] for m in counts['models'].values()
                       if isinstance(m, dict) and type(m.get(key)) is int)

        return total('responses') > 0 and total('cost_n') == 0
    except Exception:
        return False


def over_cap(limits, readings):
    """[{'meter', 'spent', 'cap', 'coverage'}] for each meter with a cap in `limits`
    (host_limits) whose reading (meter_readings) is essential and whose spend has reached it:
    spent >= cap, the threshold at which the meter's broker declines new jobs. The cap is the
    host record's, never the reading's own (frozen at its last charge), and the reading's as_of
    is no freshness test (it moves only on a charge). The reading's coverage is carried along
    ('complete' when it has none) and never moves the threshold. A meter with no cap, no
    reading, an optional reading, or anything unusable is not over."""
    out = []
    caps = limits.get('cost_usd') if isinstance(limits, dict) else None
    if not isinstance(caps, dict) or not isinstance(readings, dict):
        return out
    for meter in sorted(m for m in caps if isinstance(m, str)):
        cap, r = caps[meter], readings.get(meter)
        if not nsight_pricing.valid_cap(cap) or not isinstance(r, dict) or r.get('meter') != meter:
            continue
        if r.get('essential') is not True or not nsight_pricing.amount(r.get('spent')):
            continue
        spent = float(r['spent'])
        if spent >= cap:
            coverage = r['coverage'] if r.get('coverage') in nsight_pricing.COVERAGES else 'complete'
            out.append({'meter': meter, 'spent': spent, 'cap': float(cap), 'coverage': coverage})
    return out


def notify_enabled(root=None):
    """True only when the host record (host_record) has notify exactly True: the operator set
    up email on this host. False on anything else: absent, false, any other value, corrupt or
    unreadable."""
    try:
        rec = host_record(root)
        return bool(rec) and rec.get('notify') is True
    except Exception:
        return False


def over_text(o):
    """What one entry of over_cap spent of its cap, in a few words; marked an estimate when the
    reading's coverage is not complete."""
    text = f"{o['meter']} has spent ${o['spent']:.2f} of its ${o['cap']:.2f} budget"
    return text if o.get('coverage', 'complete') == 'complete' else text + ' (estimate)'


def _held(head, tail, root):
    """A limit banner: what holds the loop (`head`), what the orchestrator does now, and how
    the loop resumes (`tail`)."""
    if notify_enabled(root):
        return (head + '. Do not dispatch subagents (nsight-notify is the only exception). Notify '
                'the operator with nsight-notify, tell them in your reply, and end your turn. ' + tail)
    return head + '. Do not dispatch subagents. Tell the operator in your reply and end your ' \
        'turn. ' + tail


def cost_banner(root=None):
    """The COST BUDGET REACHED line while an essential meter of the session at <root or
    git_root()> is over its cap (over_cap of the host record and the meters' readings), read
    now; '' when none is. A status line beside the fold, never in it: nsight-frontier prints it
    first, post-compact-inject re-injects it, and guard-cost-dispatch refuses with it; it names
    nsight-notify when notify_enabled. Never
    raises: any failure reads as nothing over."""
    try:
        over = over_cap(host_limits(root), meter_readings(root))
        if not over:
            return ''
        return _held('COST BUDGET REACHED: ' + '; '.join(over_text(o) for o in over),
                     'The loop resumes when the operator raises the budget.', root)
    except Exception:
        return ''


def cycle_banner(folded, root=None):
    """The CYCLE LIMIT REACHED line while the session `folded` owes its next proposal with as
    many cycles started as the operator's limit (host_limits of <root or git_root()>) allows;
    '' otherwise. A cycle in flight finishes: only the next one waits. Shown and enforced where
    cost_banner is, and like it names nsight-notify when notify_enabled. Never raises."""
    try:
        limit, started = host_limits(root).get('max_cycles'), folded.get('cycles_started') or 0
        if limit is None or started < limit or not _nsight_fold.has_open(folded, 'propose_required'):
            return ''
        head = (f'CYCLE LIMIT REACHED: {started} cycle{"s" if started != 1 else ""} started, '
                f'limits.max_cycles is {limit}')
        return _held(head, 'The loop resumes when the operator raises the limit; if the operator '
                     'asks to close the session out instead, run `nsight-emit-event close-out`.',
                     root)
    except Exception:
        return ''


def limit_banners(folded, root=None):
    """The banners of every operator limit holding the loop now: cost_banner's and
    cycle_banner's, in that order; [] when none is."""
    return [b for b in (cost_banner(root), cycle_banner(folded, root)) if b]
