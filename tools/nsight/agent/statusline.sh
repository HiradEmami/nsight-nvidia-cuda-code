#!/bin/bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Nsight AI Agent status line — the footer of the interactive orchestrator TUI.
#
# Claude Code invokes this on each render event (new assistant message, compact,
# mode change), debounced ~300ms, and every 5 s (refreshInterval in settings.json, so a
# budget change shows without a new message), and displays stdout. Keep it fast (<100ms) and
# fork-light: a slow script is cancelled mid-render. Session context arrives as
# JSON on stdin; .nsight/ files are read directly (they may not exist yet on a fresh
# session — degrade, never error). The rendering is nsight_statusline.py, next to this
# wrapper; it is imported, not run as a script, so its cached bytecode is used.
#
# Renders one line:
#   ⬢ <session-name> · <kind>[:<gpu>] · ctx <N>% · <meter> $<spent>[/$<budget>] ...   detach: ctrl-\ ctrl-q
# One segment per meter: ` est.` after the spend when the meter's coverage is not complete,
# ` !` at 80% of its budget or over it, `(no cost reported)` for a reported-cost inference preset
# whose provider sent no cost. Segments with nothing to show are omitted.

dir=$(dirname "$(readlink -f "$0")")
# -I keeps the session clone (the cwd) and PYTHONPATH off sys.path, so a project file named
# json.py cannot shadow the standard library; any failure prints the bare name line.
exec python3 -I -c '
import sys
try:
    sys.path.insert(0, sys.argv[1])
    import nsight_statusline
    nsight_statusline.main()
except BaseException:
    try:
        import os
        print("\033[1m⬢ " + os.path.basename(os.getcwd()) + "\033[0m")
    except BaseException:
        pass
' "$dir"
