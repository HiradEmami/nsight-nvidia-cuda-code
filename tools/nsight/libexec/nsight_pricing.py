# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The inference meter's pricing: the proxy's token counts (counts.json) priced by the provider
preset's list prices (prices.json), both already parsed; and the rules of the operator's limits
(parse_limits) and the meters' readings. Shared by the host (nsight_hostrec, nsight-summary, nsight_sessionview) and the
agent's hooks (_nsight_limits, _nsight_session_config, beside which the agent image carries it).

Stdlib only, no file I/O, never raises.
"""
import fnmatch
import math
import re

USAGE_FORMATS = ('anthropic', 'openai')
MAX_COST_CAP = 1e7  # the largest cost budget; a total that overflows reads as this
METER_RE = re.compile(r'[a-z][a-z0-9-]{1,31}')  # a cost meter (an integration name)
COVERAGES = ('complete', 'partial', 'assumed')
# Per-model counters the proxy keeps beside the token buckets: responses counted, how many of
# them carried a reported cost, and the sum of those costs in integer nano-dollars.
META_BUCKETS = ('responses', 'cost_n', 'cost_nusd')


def finite(v):
    """A JSON number that is a finite real (no bool; an int too large for a float is not)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    if isinstance(v, int):
        return abs(v) <= 1 << 1000  # beyond any reading, and float() never overflows on it
    return math.isfinite(v)


def amount(v):
    """A finite number >= 0."""
    return finite(v) and v >= 0


def valid_cap(v):
    """A cost budget: a finite number 0 <= v <= MAX_COST_CAP (0 is a cap)."""
    return finite(v) and 0 <= v <= MAX_COST_CAP


def valid_cycles(v):
    """A cycle limit: an int >= 1 (not a bool)."""
    return isinstance(v, int) and not isinstance(v, bool) and v >= 1


def _shown(value):
    """A value as the operator sees it: repr-escaped, bounded."""
    return ascii(value)[:200]


def parse_limits(lim):
    """(limits, errors) of a host record's `limits`: the valid part, {'max_cycles': int >= 1,
    'cost_usd': {meter: float}} with each key absent when unset, and one reason per invalid
    entry. None is ({}, [])."""
    out, errors = {}, []
    if lim is None:
        return out, errors
    if not isinstance(lim, dict):
        return out, ["limits: not an object: %s" % _shown(lim)]
    for key, value in lim.items():
        if key == "max_cycles":
            if valid_cycles(value):
                out[key] = value
            else:
                errors.append("limits.max_cycles: not a whole number >= 1: %s" % _shown(value))
        elif key == "cost_usd":
            if not isinstance(value, dict):
                errors.append("limits.cost_usd: not an object: %s" % _shown(value))
                continue
            caps = {}
            for meter, cap in value.items():
                if not isinstance(meter, str) or METER_RE.fullmatch(meter) is None:
                    errors.append("limits.cost_usd: not a meter name: %s" % _shown(meter))
                elif not valid_cap(cap):
                    errors.append("limits.cost_usd.%s: not a number from 0 to %g: %s"
                                  % (meter, MAX_COST_CAP, _shown(cap)))
                else:
                    caps[meter] = float(cap)
            if caps:
                out[key] = caps
        else:
            errors.append("limits: unknown limit %s" % _shown(key))
    return out, errors


def valid_reading(stem, r):
    """A meter's reading in meters/<stem>.json: {"meter": stem, "essential": bool, "unit": "usd",
    "spent": amount, "cap": amount or None, "coverage": one of COVERAGES, "as_of": number};
    any other key is ignored."""
    return (isinstance(r, dict)
            and isinstance(r.get('meter'), str) and METER_RE.fullmatch(r['meter']) is not None
            and r['meter'] == stem
            and isinstance(r.get('essential'), bool)
            and r.get('unit') == 'usd'
            and amount(r.get('spent'))
            and ('cap' in r and (r['cap'] is None or amount(r['cap'])))
            and r.get('coverage') in COVERAGES
            and finite(r.get('as_of')))


def _count(v):
    """A token count as a float: a finite, non-negative number; anything else is 0."""
    return float(v) if amount(v) else 0.0


def price_for(models, model):
    """(prices, used_fallback) for a model name: the longest matching glob (then the
    lexicographically first) among the non-"*" entries, else the "*" entry, else (None, False).
    A model that is not a string or a `models` that is not a mapping is (None, False)."""
    if not isinstance(models, dict) or not isinstance(model, str):
        return None, False
    try:
        hits = sorted((g for g in models if isinstance(g, str) and g != '*'
                       and fnmatch.fnmatchcase(model, g)), key=lambda g: (-len(g), g))
        if hits:
            return models[hits[0]], False
        if '*' in models:
            return models['*'], True
    except Exception:
        pass
    return None, False


def _price_model(row, used):
    """(usd, priced_everything) for one model's used buckets at its price row."""
    usd, whole = 0.0, True
    for bucket, n in used.items():
        price = row.get(bucket)
        cost = n * float(price) / 1e6 if amount(price) else math.inf
        if not math.isfinite(cost):
            whole = False
            continue
        usd += cost
    return usd, whole


def sum_tokens(counts):
    """The counters unpriced, as price_counts counts them: {"models": {model: {bucket: int}},
    "tokens": {bucket: int}}, leaving out a model with no positive count. None when `counts`
    has no `models` mapping. For a preset with no prices."""
    try:
        if not isinstance(counts, dict) or not isinstance(counts.get('models'), dict):
            return None
        models, tokens = {}, {}
        for model, buckets in counts['models'].items():
            if not isinstance(buckets, dict):
                continue
            used = {b: int(_count(n)) for b, n in buckets.items()
                    if b not in META_BUCKETS and _count(n) > 0}
            if used:
                models[model] = used
                for b, n in used.items():
                    tokens[b] = tokens.get(b, 0) + n
        return {'models': models, 'tokens': tokens}
    except Exception:
        return None


def price_counts(counts, prices):
    """The counters priced: {"spent", "coverage", "as_of", "models": {model: {"usd", "coverage",
    "tokens": {bucket: int}}}, "tokens": {bucket: int}, "incomplete": int, "unparsed": int}.

    A model with no positive count is left out. Each model is priced by price_for, a bucket at
    tokens x USD per million tokens / 1e6. A model's coverage is "partial" when it has no price
    row or a bucket with tokens has no price, else "assumed" when the "*" fallback priced it,
    else "complete"; the overall coverage is the worst of the models', and "partial" when a
    response went unmeasured (`incomplete` or `unparsed` nonzero). as_of is the counters'
    `updated` (0.0 when not a number); a total that is not finite is MAX_COST_CAP. None when
    `prices` has no known `format` or neither `"cost": "reported"` nor a `models` mapping, or
    `counts` has no `models` mapping.

    A reported-cost preset (`"cost": "reported"`) has no price table: a model's usd is its
    `cost_nusd` / 1e9, and its coverage is "complete" only when `responses` > 0 and `cost_n` ==
    `responses` (every response carried a cost), else "partial". META_BUCKETS are the proxy's
    bookkeeping, never tokens: they are not in any token sum nor an unpriced bucket. A model with
    no token but a positive reported cost is still listed."""
    try:
        if not isinstance(prices, dict) or not isinstance(counts, dict):
            return None
        table = prices.get('models')
        reported = prices.get('cost') == 'reported'
        if prices.get('format') not in USAGE_FORMATS or not (reported or isinstance(table, dict)):
            return None
        if not isinstance(counts.get('models'), dict):
            return None
        spent, partial, assumed = 0.0, False, False
        models, tokens = {}, {}
        for model, buckets in counts['models'].items():
            if not isinstance(buckets, dict):
                continue
            used = {b: _count(n) for b, n in buckets.items()
                    if b not in META_BUCKETS and _count(n) > 0}
            cost_nusd = _count(buckets.get('cost_nusd'))
            if not used and not (reported and cost_nusd > 0):
                continue
            if reported:
                usd = cost_nusd / 1e9
                responses = _count(buckets.get('responses'))
                whole = responses > 0 and _count(buckets.get('cost_n')) == responses
                coverage, fallback, row = 'complete' if whole else 'partial', False, None
            else:
                row, fallback = price_for(table, model)
                if isinstance(row, dict):
                    usd, whole = _price_model(row, used)
                else:
                    usd, whole = 0.0, False
                coverage = 'partial' if not whole else 'assumed' if fallback else 'complete'
            partial = partial or not whole
            assumed = assumed or (fallback and isinstance(row, dict))
            spent += usd
            ints = {b: int(n) for b, n in used.items()}
            for b, n in ints.items():
                tokens[b] = tokens.get(b, 0) + n
            models[model] = {'usd': usd if math.isfinite(usd) else MAX_COST_CAP,
                             'coverage': coverage, 'tokens': ints}
        incomplete, unparsed = _count(counts.get('incomplete')), _count(counts.get('unparsed'))
        if incomplete > 0 or unparsed > 0:
            partial = True
        updated = counts.get('updated')
        return {'spent': spent if math.isfinite(spent) else MAX_COST_CAP,
                'coverage': 'partial' if partial else 'assumed' if assumed else 'complete',
                'as_of': float(updated) if finite(updated) else 0.0,
                'models': models, 'tokens': tokens,
                'incomplete': int(incomplete), 'unparsed': int(unparsed)}
    except Exception:
        return None
