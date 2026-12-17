#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Nsight AI Agent status line: renders the whole footer of the interactive TUI in one process.

  ⬢ <session-name> · <kind>[:<gpu>] · ctx <N>% · <meter> $<spent>[/$<budget>] ...   detach: ctrl-\\ ctrl-q

Claude Code runs this on every render with the session context as JSON on stdin. Stdlib
only; it never raises and never writes to stderr. Meter segments are plain text (no color).
"""
import json
import os
import sys

sys.path.insert(1, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'hooks'))

DIM, RST, BOLD = '\033[2m', '\033[0m', '\033[1m'


def _fallback(cwd):
    return f'{BOLD}⬢ {os.path.basename(cwd)}{RST}'


def _money(x):
    return f'${x:.2f}'


def meter_segments(root):
    """The meters' plain-text segments in display order: inference first, then by name. A meter
    other than inference with no spend and no budget has nothing to show (a broker publishes its
    reading before its first job); inference always shows, so a $0.00 that never moves is seen."""
    import _nsight_limits as limits
    readings = limits.meter_readings(root)
    caps = (limits.host_limits(root) or {}).get('cost_usd') or {}
    no_cost = 'inference' in readings and limits.inference_no_cost_reported(root)
    out = []
    for meter in sorted(readings, key=lambda m: (m != 'inference', m)):
        r = readings[meter]
        spent = float(r['spent'])
        cap = caps.get(meter)
        if meter != 'inference' and spent <= 0 and cap is None:
            continue
        seg = f'{meter} {_money(spent)}'
        if cap is not None:
            seg += f'/${cap:g}'
        if meter == 'inference' and no_cost:
            seg += ' (no cost reported)'
        elif r.get('coverage', 'complete') != 'complete':
            seg += ' est.'
        if cap is not None and round(spent * 100) * 5 >= round(cap * 100) * 4:
            seg += ' !'
        out.append(seg)
    return out


def _ctx(stdin):
    v = (stdin.get('context_window') or {}).get('used_percentage')
    if isinstance(v, bool) or v is None:
        return ''
    if isinstance(v, (int, float)):
        return str(int(v))
    return str(v).rsplit('.', 1)[0] if v != '' else ''


def render(stdin_text, cwd_default):
    try:
        data = json.loads(stdin_text)
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    ws = data.get('workspace')
    ws = ws if isinstance(ws, dict) else {}
    # project_dir is the clone root; current_dir follows the orchestrator's cd into subdirectories.
    cwd = next((c for c in (ws.get('project_dir'), ws.get('current_dir'), data.get('cwd'))
                if isinstance(c, str) and c), cwd_default)

    name = ''
    try:
        import _nsight_limits as limits
        n = (limits.host_record(cwd) or {}).get('name')
        name = n if isinstance(n, str) else ''
    except Exception:
        pass
    name = name or os.path.basename(cwd)

    substrate = ''
    if os.path.isfile(os.path.join(cwd, '.nsight', 'session.yaml')):
        try:
            import _nsight_session_config as sc
            flat = sc.read_config(cwd)
            kind = flat.get('substrate.kind')
            gpu = flat.get('substrate.gpu')
            substrate = (f'{kind}:{gpu}' if gpu else str(kind)) if kind else ''
        except Exception:
            pass

    line = f'{BOLD}⬢ {name}{RST}'
    if substrate:
        line += f' {DIM}·{RST} {substrate}'
    ctx = _ctx(data)
    if ctx:
        line += f' {DIM}·{RST} ctx {ctx}%'
    try:
        for seg in meter_segments(cwd):
            line += f' {DIM}·{RST} {seg}'
    except Exception:
        pass
    return line + f'   {DIM}detach: ctrl-\\ ctrl-q{RST}'


def main():
    try:
        text = sys.stdin.read()
    except Exception:
        text = ''
    try:
        out = render(text, os.getcwd())
    except Exception:
        try:
            out = _fallback(os.getcwd())
        except Exception:
            out = f'{BOLD}⬢{RST}'
    try:
        print(out)
    except Exception:
        pass


if __name__ == '__main__':
    main()
