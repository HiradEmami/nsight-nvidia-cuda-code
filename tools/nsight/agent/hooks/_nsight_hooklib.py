# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Writing the workflow's event log, and the Stop hooks that do.

The JSON outcome-record extractor (parse_outcome_record), the event writers (new_event,
append_event), a role's report and artifacts made read-only (rehome_report, freeze_dir), the
frontier as nsight-frontier prints it (frontier_text), and run_hook: the shared body of every
stop-<role> entrypoint.

The hook library is eight flat modules in this directory, each importing only those below it:
_nsight_hookio (a hook's stdin and stdout), _nsight_events and _nsight_session_config at the bottom, then
_nsight_fold (the log and its fold), _nsight_limits, _nsight_knowledge, _nsight_session_block, then this one.
Each refers to another's names module-qualified (_nsight_fold.git_root()), so a test that patches a
name on its module reaches every caller. Every importer but two (the hooks and helpers beside it)
runs by path from this directory, so its own dir is sys.path[0] and the modules resolve with no
path manipulation. The status line (agent/nsight_statusline.py) and libexec/nsight-run are the two
importers outside it: each puts hooks/ on sys.path.
"""
import json
import os
import subprocess
from pathlib import Path

import _nsight_hookio
import _nsight_fold
import _nsight_limits
import _nsight_session_config


# ── the outcome record and the frontier ───────────────────────────────────────

def parse_outcome_record(text):
    """Extract a subagent's structured outcome record from its return text.

    The preferred outcome channel: a subagent's final message is a single JSON
    object (the machine-readable record; its narrative lives in a side-channel
    .md the record points to). This tolerates a ```json fence or surrounding
    prose: every '{' is tried as the start of a strict JSON object (no lenient
    repair), a decoded object is skipped whole so its nested objects are never
    candidates, and the LAST top-level object wins. Prose before the record may
    hold braces that are not JSON — shell brace expansions like `gate{1,2,3}.log`
    or `Mma{5,7}` — and those fail to decode and are passed over. Returns the
    dict, or None when no object decodes; each role's resolver treats None as an
    unparseable outcome.
    """
    if not isinstance(text, str):
        return None
    decoder = json.JSONDecoder()
    found = None
    i = text.find('{')
    while i != -1:
        try:
            obj, end = decoder.raw_decode(text, i)
        except ValueError:
            i = text.find('{', i + 1)
            continue
        found = obj
        i = text.find('{', end)
    return found



def frontier_text(events, root):
    """The workflow frontier as nsight-frontier prints it, from the session's `events` and its
    <root>/.nsight (the host record, the meters' readings, the config): the limit banners, the
    open obligations, then one line per fact the fold holds (CHECKPOINT:, ORIGIN:, CYCLE:,
    ...), and the latest REPORT: and ARTIFACTS: pointers. With no events, the banners alone:
    '' when no limit holds the loop either."""
    folded = _nsight_fold.fold_frontier(events)
    # An operator limit holding the loop: status lines before the frontier.
    lines = _nsight_limits.limit_banners(folded, root)
    if not events:
        return '\n'.join(lines)
    ob_status = _nsight_fold.format_obligations(folded)
    lines.append(ob_status if ob_status else 'No open obligations.')

    # The current checkpoint the loop stands on — derived from the log, not a git scan.
    # None until the first checkpoint is accepted (verify verified + adversary PASS/FLAG).
    lc = folded.get('last_checkpoint')
    if lc and lc.get('commit'):
        lines.append(f'CHECKPOINT: {lc["commit"]}')
    origin = folded.get('origin')
    if origin and origin.get('commit'):
        lines.append(f'ORIGIN: {origin["commit"]}')
    # What HEAD carries above the floor — present only when HEAD is not the checkpoint.
    above = _nsight_fold.format_kept(folded)
    if above:
        lines.append(above)

    lines.append(f'CYCLE: {folded["cycle_no"]}')

    # The config file differs from the one the ledger last recorded: it was written around
    # nsight-session-config, so no measurement since can be trusted to the recorded commands.
    if _nsight_session_config.drift(root):
        lines.append('CONFIG DRIFT: .nsight/session.yaml is not the config the ledger recorded '
                     '(written around nsight-session-config). Stop and report it to the operator.')

    # The domain this cycle's proposal named, if any — what the acting roles are being
    # seeded with. Absent when the proposal named none, so the line's presence is itself
    # the signal that this cycle is running under a domain.
    cd = folded.get('cycle_domain')
    if cd:
        lines.append(f'CYCLE DOMAIN: {cd}')

    # The in-flight cycle's intent — the contract every acting role works under.
    ci = folded.get('cycle_intent')
    if ci:
        lines.append(f'CYCLE INTENT: {ci}')

    # The latest close-out review's report. Pinned here because REPORT: below moves on to
    # newer reports if the loop resumes after the review.
    rr = folded.get('review_report')
    if rr:
        lines.append(f'REVIEW: {rr}')

    # The latest end-to-end measurement. Pinned like REVIEW: — the close-out review reads it.
    e2e = folded.get('e2e_report')
    if e2e:
        lines.append(f'E2E: {e2e}')

    # The adversary's open findings — the lessons and gate gaps the session has not yet closed.
    open_findings = _nsight_fold.format_findings(folded.get('findings') or {})
    if open_findings:
        lines.append('OPEN FINDINGS:\n' + open_findings)

    # Latest concrete output locations, scanning newest-first over the events the fold took —
    # the REPORT: / ARTIFACTS: pointers the orchestrator threads into the next brief without
    # inventing a path.
    taken = [ev for ev in reversed(events) if ev['id'] not in folded['ignored']]
    report = next((ev['summary_pointer'] for ev in taken if ev.get('summary_pointer')), None)
    if report:
        lines.append(f'REPORT: {report}')
    arts = next((ev['outcome']['artifacts'] for ev in taken if ev['outcome'].get('artifacts')),
                None)
    if arts:
        lines.append('ARTIFACTS: ' + format_artifacts(arts))

    return '\n'.join(lines)


# ── writing the event log ─────────────────────────────────────────────────────
# The writers append through _nsight_session_config.append_line, never following a symlink; what
# an event is lives in _nsight_events.


def new_event(outcome, summary, role, agent_id=None, summary_pointer=None):
    """A new event with its id and time."""
    import _nsight_events
    return _nsight_events.new(outcome, summary, role, agent_id=agent_id,
                           summary_pointer=summary_pointer)


def append_event(root, event):
    """Append one event as a single JSON line to the session's log,
    <root>/.nsight/events.jsonl (_nsight_session_config.EVENTS_REL); ValueError, with nothing written, for one that
    is not an event (event_problem); _nsight_session_config.ConfigError
    when the log or its directory is not plain (a symlink). The writers run in the session one at
    a time: role Stop hooks, nsight-emit-event, emit-dispatch, task-notification
    and nsight-session-config, each through _nsight_session_config.append_line."""
    problem = _nsight_fold.event_problem(event)
    if problem:
        raise ValueError('not an event: %s' % problem)
    _nsight_session_config.append_line(root, _nsight_session_config.EVENTS_REL,
                                    json.dumps(event) + '\n')


def _freeze(path):
    """Clear a file's write bits (read and execute bits stay), so a later step that
    overwrites it in place fails loud instead of silently replacing evidence. A guard-rail:
    the agent can chmod it back. Best-effort. Only files are frozen, never directories, so
    a later step can still write beside them (a .sqlite export next to a report) and
    teardown can remove them."""
    try:
        mode = os.stat(path).st_mode
        os.chmod(path, mode & ~0o222)
    except Exception:
        pass


def rehome_report(session_root, index, subagent, report_path):
    """MOVE a subagent's prose report to its read-only per-event home and return
    that path (session-relative), or None if there's nothing to move.

    A subagent writes its narrative to a transient handoff path and names it in the
    record's `report` field. The hook MOVES it to .nsight/summaries/<NNNN>-<subagent>.md, read
    only, so no fixed-name file lingers for a later pass to overwrite. `index` is the role's
    own number, the one its artifact directory carries; a resumed worker's later report is
    <NNNN>-<subagent>-<k>.md. Downstream subagents are handed the exact summary_pointer by
    the orchestrator; they never guess a path."""
    if not report_path:
        return None
    src = session_root / report_path
    if not src.is_file():
        return None
    summaries = session_root / '.nsight/summaries'
    summaries.mkdir(parents=True, exist_ok=True)
    dest = summaries / f'{index:04d}-{subagent}.md'
    k = 2
    while dest.exists():
        dest = summaries / f'{index:04d}-{subagent}-{k}.md'
        k += 1
    try:
        dest.write_text(src.read_text())
        if src.resolve() != dest.resolve():
            src.unlink()  # move, not copy — kill the overwritable natural path
    except Exception:
        return None
    _freeze(dest)  # read-only: a later overwrite fails loud, not silently
    return str(dest.relative_to(session_root))


ARTIFACTS_DIR = '.nsight/artifacts'


# An ARTIFACTS: list longer than this collapses each artifact directory to one entry.
ARTIFACTS_LISTED_MAX = 10


def format_artifacts(paths):
    """The ARTIFACTS: value for a list of artifact paths. Up to ARTIFACTS_LISTED_MAX paths
    are listed as given. A longer list names each top-level directory under .nsight/artifacts/
    once, as `<dir>/ (<n> files)` with n the paths listed beneath it, in first-seen order;
    files directly in .nsight/artifacts/ or outside it stay listed individually."""
    paths = [str(p) for p in paths]
    if len(paths) <= ARTIFACTS_LISTED_MAX:
        return ', '.join(paths)
    root = Path(ARTIFACTS_DIR)
    counts = {}
    for p in paths:
        rel = Path(p).relative_to(root) if Path(p).is_relative_to(root) else None
        key = f'{root / rel.parts[0]}/' if rel is not None and len(rel.parts) > 1 else p
        counts[key] = counts.get(key, 0) + 1
    return ', '.join(f'{key} ({n} files)' if key.endswith('/') else key
                     for key, n in counts.items())


def role_index(events, agent_id):
    """The index of a role's first dispatch event: the number its artifact directory and
    its report carry. None when the log holds no dispatch for agent_id."""
    if not agent_id:
        return None
    for i, ev in enumerate(events):
        if ev['role'] == 'dispatch' and ev.get('agent_id') == agent_id:
            return i
    return None


def role_dir(index, role):
    """A role's artifact directory, session-relative: .nsight/artifacts/<NNNN>-<role>."""
    return f'{ARTIFACTS_DIR}/{index:04d}-{role}'


def freeze_dir(session_root, rel_dir):
    """Freeze every file under a role's artifact directory once the role has stopped."""
    root = session_root / rel_dir
    if not root.is_dir():
        return
    for path in root.rglob('*'):
        if path.is_file() and not path.is_symlink():
            _freeze(path)


# ── Stop-hook entrypoint plumbing ───────────────────────────────────────────────
#
# run_hook is the shared body of every role Stop hook (the stop-<role> executables).
# Each entrypoint owns ONE role's outcome resolution — a resolve(rec) function — and
# passes its role as a literal. That role is the event's `role`, which keys TRANSITIONS
# when the fold replays the log.
#
# This hook is a SCRIBE, not a messenger. It RECORDS the subagent's outcome to the
# append-only event log (.nsight/events.jsonl, the single source of truth for workflow
# state) and emits nothing, except once for a record naming a report that does not exist,
# breaking its role's contract, or leaving the branch or tree not as its role leaves them
# (run_hook). It runs as a role's frontmatter `Stop` hook under Claude (SubagentStop at
# runtime) and as a SubagentStop hook in the Codex config; either way its output is a
# stop-DECISION aimed at the just-finished SUBAGENT: any additionalContext or `decision:block` is read by that
# subagent as "keep going," re-prompting it into a duplicate-event loop.
# The orchestrator instead PULLS its view by running nsight-frontier (which folds this
# same log) after each subagent finishes — so the frontier, REPORT, and ARTIFACTS are
# all derived from the log on demand and this hook need not emit them.


# Paths a launch mounts into the clone: operator skills, for Claude and for Codex.
MOUNTED_PATHS = ('.claude/skills', '.agents/skills')
# What nsight-run writes in every output directory it returns (nsight_jobs.JOB_DIR).
JOB_RECORD_DIR = '.nsight-job'
# The changed paths a tree problem names before it counts the rest.
TREE_PATHS_SHOWN = 8


def _in_job_output(session_root, path):
    """Whether `path` (clone-relative) is under a directory nsight-run returned a job's output to."""
    parent = Path(path).parent
    while parent != Path('.'):
        if (session_root / parent / JOB_RECORD_DIR).is_dir():
            return True
        parent = parent.parent
    return False


def git_output(root, *args):
    """git's stdout, or None when git fails."""
    try:
        return subprocess.run(['git', '-C', str(root), *args], capture_output=True, text=True,
                              check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None


def dispatch_head(events, agent_id):
    """The HEAD a role was dispatched on (emit-dispatch records it), or None."""
    index = role_index(events, agent_id)
    return (events[index].get('outcome') or {}).get('head') if index is not None else None


def tree_problems(session_root, subagent, rec, head_at_dispatch):
    """How the branch and working tree differ from what `subagent` leaves: apply leaves HEAD
    on the commit it reports (committed) or where it was dispatched (anything else), every
    other role leaves HEAD where it was dispatched, and every role leaves no change outside
    .nsight/, the mounted skills and the untracked output directories nsight-run returned. [] when
    they match, or when git cannot say."""
    head = (git_output(session_root, 'rev-parse', 'HEAD') or '').strip()
    if not head:
        return []
    problems = []
    committed = subagent == 'apply' and isinstance(rec, dict) and rec.get('outcome') == 'committed'
    if committed:
        named = (git_output(session_root, 'rev-parse', '--verify', '--quiet',
                            f'{rec.get("commit")}^{{commit}}') or '').strip()
        if named != head:
            problems.append(f'your record reports commit {rec.get("commit")}, but HEAD is '
                            f'{head[:12]}: report the commit HEAD is on')
    elif head_at_dispatch and head != head_at_dispatch:
        problems.append(f'HEAD moved from {head_at_dispatch[:12]} to {head[:12]}, and only '
                        'apply commits a candidate: put the branch back on '
                        f'{head_at_dispatch[:12]}')
    status = git_output(session_root, 'status', '--porcelain', '-z', '--untracked-files=all',
                        '--', '.', *(f':(exclude){p}' for p in MOUNTED_PATHS))
    paths, entries = [], iter((status or '').split('\0'))
    for entry in entries:
        if len(entry) > 3:
            if not (entry[:2] == '??' and _in_job_output(session_root, entry[3:])):
                paths.append(entry[3:])
            if entry[0] in 'RC':
                next(entries, None)  # a rename's or copy's source path
    if paths:
        shown = ', '.join(paths[:TREE_PATHS_SHOWN])
        more = len(paths) - TREE_PATHS_SHOWN
        problems.append(f'the working tree has changes outside .nsight/: {shown}'
                        + (f' (+{more} more)' if more > 0 else '')
                        + ': restore tracked files and move scratch files into your artifact '
                        'directory')
    return problems


def run_hook(subagent, resolve, check=None):
    """Record one subagent's outcome as an event, then return silently.

    `subagent` is the role literal (e.g. 'apply') — it lands in the event and keys the
    fold's transition rule. `resolve(rec)` is this role's outcome resolver: given the
    parsed JSON record (dict) or None, it returns
    (event_outcome: dict, summary: list[str]) — the decision inputs the transition
    rules replay and the human trace lines. The generic report/artifacts capture and
    all plumbing (stdin, log path, rehome, append) are shared here. `check(rec, session_root,
    artifact_dir)`, when given, returns why the record breaks the role's contract, or None; a
    reason sends the role back once, with a missing report's.
    """
    payload = _nsight_hookio.hook_payload()
    if not payload:
        return

    # SubagentStop delivers the subagent's final message as last_assistant_message
    # (always a string). No other shape is read.
    result = payload.get('last_assistant_message')
    if not isinstance(result, str):
        result = ''

    rec = parse_outcome_record(result)
    event_outcome, summary = resolve(rec)

    # Any subagent may attach a prose `report` (narrative) and/or `artifacts`
    # (machine files). Both are captured generically so every subagent shares one
    # contract, regardless of what its resolver routed on: the report is moved to
    # summary_pointer, the artifacts are listed in the outcome.
    report = rec.get('report') if rec else None
    report = report if isinstance(report, str) and report else None
    arts = rec.get('artifacts') if rec else None
    raw_artifacts = arts if isinstance(arts, list) and arts else None

    session_root = _nsight_fold.git_root()
    events = _nsight_fold.read_events(session_root)
    agent_id = payload.get('agent_id')
    # The role's number, given to it at dispatch with its artifact directory; a role the log
    # never dispatched takes this event's index.
    index = role_index(events, agent_id)
    if index is None:
        index = len(events)
    # A report the record names but the step never wrote, and a record that breaks the
    # role's contract: send the step back once, with every reason, before anything is
    # recorded. A second Stop records the outcome as it is, and so does a resumed worker
    # re-reporting (its report already moved on its first Stop).
    reported = agent_id and any(ev.get('agent_id') == agent_id and ev['role'] == subagent
                                for ev in events)
    # The branch and tree as the role leaves them: the first Stop sends the role back to fix
    # them; a second Stop records no outcome and hands the tree to the operator (apply_dirty).
    problems = [] if reported else tree_problems(session_root, subagent, rec,
                                                 dispatch_head(events, agent_id))
    if not payload.get('stop_hook_active') and not reported:
        reasons = []
        if report and not (session_root / report).is_file():
            reasons.append(f'Your record names the report {report}, which does not exist. Write '
                           'it there.')
        if check is not None and rec:
            reasons.append(check(rec, session_root, role_dir(index, subagent)))
        if problems:
            reasons.append('Before you stop, ' + '; '.join(problems) + '.')
        reasons = [r for r in reasons if r]
        if reasons:
            print(json.dumps({'decision': 'block', 'reason': ' '.join(
                reasons + ['Then end with the record again.'])}))
            return
    if problems:
        dirty = new_event(
            {'of': subagent, 'problems': problems},
            [f'    {subagent} stopped with the tree not as its role leaves it: {p}'
             for p in problems],
            role='dirty', agent_id=agent_id if isinstance(agent_id, str) and agent_id else None)
        append_event(session_root, dirty)
        return

    # The role wrote its artifacts in its own directory under the names it cites; freeze
    # them so a later step that overwrites one fails loud.
    freeze_dir(session_root, role_dir(index, subagent))
    if raw_artifacts is not None:
        event_outcome['artifacts'] = raw_artifacts
        summary.append('    artifacts: ' + ', '.join(str(a) for a in raw_artifacts))
    # Re-home a prose report (if named) to a read-only per-event path.
    pointer = rehome_report(session_root, index, subagent, report) if report else None
    # The agent that stopped. The fold uses it to drain only that agent's obligation and to
    # ignore a second Stop from a resumed worker (stop_target).
    append_event(session_root, new_event(
        event_outcome, summary, subagent,
        agent_id=agent_id if isinstance(agent_id, str) and agent_id else None,
        summary_pointer=pointer or None))
