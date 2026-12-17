# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The workflow's state, folded from the event log.

Reading the log (git_root, read_events, event_problem), the obligation registry and its
frontier helpers, the state machine (the transitions, the cycle intents, the findings ledger) that
fold_frontier replays, the stale-Stop rule (stop_target), and the views of a fold (the trace, the
obligations, kept commits and findings as text). It reads the log and nothing else: the
operator's limits are _nsight_limits', the knowledge _nsight_knowledge's, and writing the log
_nsight_hooklib's.
"""
import subprocess
from pathlib import Path

import _nsight_session_config


def git_root(cwd=None):
    """The session working tree's root as a Path: the git root of `cwd`, or of the process's
    own cwd when `cwd` is None or git cannot answer for it. The orchestrator may have cd'd into
    a subdirectory (e.g. demo/) while scanning the repo, so .nsight/ must be resolved from the git
    root, not the cwd. Falls back to '.' when git can't answer at all rather than raising."""
    try:
        out = subprocess.check_output(
            ['git', 'rev-parse', '--show-toplevel'], cwd=cwd,
            stderr=subprocess.DEVNULL,
        ).decode().strip()
        return Path(out)
    except Exception:
        return git_root() if cwd is not None else Path('.')


# ── roles ─────────────────────────────────────────────────────────────────────
# The fold keys on the generic loop-position role every event names in `role`: a role-Stop
# hook records the role literal (e.g. 'apply'), and nsight-emit-event the orchestrator's move.
# An event whose role keys no TRANSITIONS entry is skipped by the fold — inert, never
# crashing.


# ── obligations: drain registry + in-memory frontier helpers ──────────────────
# The frontier is an in-memory list mutated by the transition rules and derived
# from the event log by fold_frontier(); these helpers operate on that list.

# The four loop roles, in loop order: propose decides a cycle, the other three act on it.
LOOP_ROLES = ('propose', 'apply', 'verify', 'adversary')

# The obligation each role, once dispatched, is working to drain.
ROLE_OBLIGATION = {
    'propose':   'propose_required',
    'apply':     'apply_required',
    'verify':    'verify_required',
    'adversary': 'adversary_required',
    'nsight-review': 'review_required',
}

# Obligation type → who drains it: a role (ROLE_OBLIGATION inverted), a revert, or the operator.
# format_obligations() renders this hint into the frontier that nsight-frontier prints, so the
# mapping never has to be restated in an agent's prose. Keep every obligation type the
# transitions open represented here.
DRAIN_TARGETS = {
    **{ob: role for role, ob in ROLE_OBLIGATION.items()},
    'discard_required':   '(revert)',
    # Not a subagent dispatch: the orchestrator pauses and asks the operator
    # (AskUserQuestion); on yes it emits a confirm event per the opening message.
    'confirm_required':   'operator (AskUserQuestion)',
}


def drain_target(ob_type):
    """Who drains an obligation of this type. Unknown types return '?' rather
    than raising — a new obligation type should degrade to a visible unknown,
    not crash the hook."""
    return DRAIN_TARGETS.get(ob_type, '?')


def open_obligation(data, ob_type, message):
    # At most one obligation of a type is open: opening a type already open is a no-op, so
    # a repeated orchestrator event cannot owe the same step twice.
    if has_open(data, ob_type):
        return
    data['open'].append({
        'type': ob_type,
        'message': message,
        # Lifecycle: an obligation is born 'pending' (owed, no worker on it). A dispatch
        # event flips it to 'running' (a subagent picked it up; agent_id names who). Its
        # role's Stop outcome either closes it (advances the loop) or — if unparseable —
        # leaves it open, and the fold resets it to 'pending' (the worker is done but
        # produced nothing foldable: re-dispatch, do not infer failure from an open one).
        'state': 'pending',
        'agent_id': None,
    })


def close_obligations_of_type(data, ob_type):
    before = len(data['open'])
    data['open'] = [ob for ob in data['open'] if ob['type'] != ob_type]
    return before - len(data['open'])


def has_open(data, ob_type):
    """True iff at least one obligation of ob_type is currently open."""
    return any(ob['type'] == ob_type for ob in data['open'])


def proposal_owed(data):
    """True iff propose_required is open with no worker on it: what a close-out drops."""
    return any(ob['type'] == 'propose_required' and ob.get('state') != 'running'
               for ob in data['open'])


def _state_note(ob):
    """The liveness annotation for an obligation line. 'running' names the owning
    agent and says wait; 'pending' says it is owed and dispatchable."""
    if ob['state'] == 'running':
        who = ob.get('agent_id')
        return f" — RUNNING{f' (agent {who})' if who else ''}: a worker is on it; wait for it to finish"
    return ' — PENDING: dispatch to the target'


def format_kept(data):
    """The ABOVE CHECKPOINT block: each accepted commit HEAD carries above the floor, oldest
    first. '' when HEAD is at the floor."""
    kept = data.get('kept') or []
    if not kept:
        return ''
    lines = ['ABOVE CHECKPOINT (accepted, kept on HEAD, not the floor — oldest first):']
    for k in kept:
        m = k.get('material')
        lines.append(f"  {k.get('commit')}  intent={k.get('intent')}  material={m if m is not None else '?'}")
    return '\n'.join(lines)


def format_obligations(data):
    if not data['open']:
        return ''
    lines = ['OPEN OBLIGATIONS (a RUNNING obligation has a live worker — wait; dispatch only PENDING ones):']
    for ob in data['open']:
        lines.append(f"  [{ob['type']}] → {drain_target(ob['type'])}{_state_note(ob)}: {ob['message']}")
    return '\n'.join(lines)

# ── the workflow state machine ────────────────────────────────────────────────
#
# fold_frontier replays the event log through TRANSITIONS, one function per role, to derive
# the session's state. Each transition owns every effect of its event, on two kinds of state
# in `data`:
#
#   obligations — data['open']: what the loop owes next. A transition closes the obligation
#                 its event drains and opens the next. An event whose outcome is not known
#                 (unparseable, UNKNOWN) closes nothing: the open obligation is the "stuck
#                 here" signal the orchestrator remediates.
#   the cycle   — data['cycle']: the in-flight proposal's intent, domain and the findings it
#                 closes, and its committed candidate; data['last_checkpoint'] (the floor),
#                 data['kept'] (accepted commits above it), data['findings'] (the ledger),
#                 and the close-out review bookkeeping.
#
# Obligation edges:
#   seed                            → propose_required
#   propose   proposal              → apply_required, or confirm_required when it requires
#                                     confirmation
#             goal-met / no-move    → review_required after productive work since the last
#                                     review, else nothing (empty frontier: the loop stops)
#             blocked               → confirm_required: no change can land until the
#                                     operator removes what blocks it (propose's report)
#   confirm   opens=<type>          → <type>
#   apply     committed             → verify_required
#             reset                 → propose_required
#   verify    verified | neutral    → adversary_required
#             failed                → the intent's 'failed' obligation (discard_required, or
#                                     confirm_required for a red origin)
#   adversary PASS | FLAG           → propose_required (accepted onto HEAD), or
#                                     confirm_required when the intent holds a FLAG
#             REJECT                → discard_required
#             REVERIFY              → verify_required, then confirm_required past MAX_REVERIFY
#   discard                         → propose_required
#   nsight-review accept|caution|reject → nothing (the orchestrator stops or reseeds)
#   reseed    once per review       → propose_required
#   close-out (operator)            → the close-out, as at propose's terminal (propose_required
#                                     open and pending only)
#   reroute   opens=<type>          → <type>, everything open set aside; a candidate not yet
#                                     accepted is dropped unless <type> acts on it
#   resolve                         → closes the named obligation, opens nothing
#   requeue / killed / dispatch     → change an obligation's liveness (pending / running), or
#                                     close a stopped worker's for the operator
#   dirty                           → closes the role's obligation, confirm_required: a role
#                                     stopped twice with the tree not as its role leaves it
#
# A transition reads only (data, outcome) and changes only data. MESSAGE strings are what
# nsight-frontier and post-compact-inject print.

# Max times the adversary may bounce one candidate back to verify (REVERIFY) before the fold
# escalates to the operator. Counted per candidate.
MAX_REVERIFY = 1

# The closed set of cycle intents and the fold rules each one carries. A proposal names its
# intent; stop-propose refuses one it does not find here. The guidance each acting role gets
# under an intent lives in the intents tree (<intents root>/<name>/) — this table holds only what the fold
# enforces:
#   productive  — an accepted cycle earns the session a close-out review
#   failed      — the obligation a failed correctness gate opens
#   floor       — an accepted cycle with a `verified` verdict moves the floor (the checkpoint
#                 every measurement compares against); otherwise it is kept above the floor
#   flag        — an adversary FLAG accepts the candidate ('accept'), or holds it for the
#                 operator ('confirm_required'): their keep accepts it, their discard reverts it
INTENTS = {
    'baseline': {'productive': False, 'failed': 'confirm_required', 'floor': True,
                 'flag': 'accept'},
    'advance':  {'productive': True,  'failed': 'discard_required', 'floor': True,
                 'flag': 'accept'},
    'refactor': {'productive': False, 'failed': 'discard_required', 'floor': True,
                 'flag': 'accept'},
    # Changes the gate, never the code: a reservation about it is the operator's call.
    'harden':   {'productive': False, 'failed': 'discard_required', 'floor': False,
                 'flag': 'confirm_required'},
}

# The rules a cycle no proposal named runs under: the close-out measurement, and a candidate
# the operator had applied with no proposal in flight.
DEFAULT_INTENT = 'advance'

# The intent of a session's first proposal, whatever it names. No later proposal may name it:
# re-recording the origin mid-session would reset the floor.
FIRST_INTENT = 'baseline'

# The close-out measurement: verify measures the origin against HEAD end to end. The fold opens
# it at a terminal; no proposal names it, so it is not in INTENTS. Its pack lives in the
# intents tree beside the proposable intents'.
CLOSEOUT_INTENT = 'e2e'


def proposal_intent(proposal, first):
    """The intent a recorded proposal runs under: the baseline for the first proposal of a
    session, whatever it names; the intent it names (stop-propose records an INTENTS name other
    than the baseline) for a later one."""
    return FIRST_INTENT if first else proposal['intent']


def _intent(data):
    """The INTENTS rules of the in-flight cycle; an advance's for the close-out measurement,
    which accepts no candidate."""
    return INTENTS.get(data['cycle']['intent'], INTENTS[DEFAULT_INTENT])


def _new_state():
    return {
        'open': [],
        # The in-flight cycle, set by its proposal and held until the next one, so the roles
        # acting on it — and a REVERIFY re-dispatch — inherit it. `candidate` is its committed
        # commit: {'commit', 'verified', 'material'}.
        'cycle': {'intent': None, 'domain': None, 'closes': [], 'candidate': None},
        # The latest recorded proposal's {'intent', 'domain'}, or None: the next is turn zero.
        # It outlives the cycle a terminal sets aside.
        'last_proposal': None,
        # The cycle number: 0 is the baseline, each later recorded proposal opens the next, and
        # so does the terminal that opens a close-out measurement. event_cycles maps each event
        # id to the cycle in flight once it folded, so the event that opens a cycle belongs to it;
        # cycle_intents maps each cycle to the intent that opened it.
        'cycle_no': 0,
        'event_cycles': {},
        'cycle_intents': {},
        # The proposals recorded after the baseline, the close-out measurement not among them:
        # cycle_banner holds the loop at the operator's cycle limit.
        'cycles_started': 0,
        'last_checkpoint': None,     # the floor: {'commit'}
        'origin': None,              # the baseline's checkpoint: {'commit'}
        'advanced': False,           # an advance has been accepted this session
        'accepted_since_e2e': False,
        # Why the loop is closing out, as the close-out's obligations say it.
        'closing': PROPOSE_DONE,
        'e2e_report': None,          # the moved report of the latest close-out measurement
        'kept': [],                  # accepted commits above the floor
        'findings': {},              # the ledger, by id
        'reverify_count': 0,
        'productive_since_review': False,
        'reseed_available': False,
        'review_report': None,
        'ignored': {},
    }


def _accept(data, moves_floor):
    """The in-flight candidate is accepted onto HEAD: it becomes the floor when it was
    verified and its intent moves the floor, and is kept above the floor otherwise. Its
    proposal's findings close, and a productive intent earns the next close-out review."""
    cand = data['cycle']['candidate']
    if cand is None:
        return
    if moves_floor and cand['verified'] and _intent(data)['floor']:
        data['last_checkpoint'] = {'commit': cand['commit']}
        data['kept'] = []
        if data['origin'] is None:
            data['origin'] = dict(data['last_checkpoint'])
    else:
        data['kept'].append({'commit': cand['commit'],
                             'intent': data['cycle']['intent'] or DEFAULT_INTENT,
                             'material': cand['material']})
        if data['origin'] is None and data['cycle']['intent'] == FIRST_INTENT:
            # A baseline the operator kept unverified: the floor stays unset, and the
            # close-out still measures from where the session began.
            data['origin'] = {'commit': cand['commit']}
    if _intent(data)['productive']:
        data['productive_since_review'] = True
    if data['cycle']['intent'] == 'advance':
        data['advanced'] = True
    data['accepted_since_e2e'] = True
    _close_findings(data['findings'], data['cycle']['closes'], cand['commit'])
    data['cycle']['candidate'] = None


def apply_seed(data, outcome):
    open_obligation(
        data, 'propose_required',
        'session started — propose the next change (turn zero is the baseline: apply is a no-op)',
    )


def apply_propose(data, outcome):
    proposal = outcome.get('proposal')
    terminal = outcome.get('outcome')
    if not proposal and terminal == 'blocked':
        close_obligations_of_type(data, 'propose_required')
        open_obligation(
            data, 'confirm_required',
            'propose is blocked: no change it can propose would land until the operator '
            'removes what blocks it, which its report names — on yes (removed), propose again '
            '(--opens propose_required)',
        )
        return
    if not proposal and terminal not in ('goal-met', 'no-move'):
        return  # unparseable: propose_required stays open, and the cycle in flight stands
    close_obligations_of_type(data, 'propose_required')
    if proposal and data['last_proposal'] is not None:
        data['cycle_no'] += 1
        data['cycles_started'] += 1
    domain = (proposal or {}).get('domain')
    domain = domain.strip().lower() if isinstance(domain, str) else ''
    closes = (proposal or {}).get('closes')
    data['cycle'] = {
        'intent': proposal_intent(proposal, data['last_proposal'] is None) if proposal else None,
        'domain': None if domain in ('', 'none') else domain,
        'closes': [c for c in closes if isinstance(c, str)] if isinstance(closes, list) else [],
        'candidate': None,
    }
    if not proposal:
        _close_out(data)
        return
    data['last_proposal'] = {'intent': data['cycle']['intent'], 'domain': data['cycle']['domain']}
    if proposal.get('requires_confirmation'):
        open_obligation(
            data, 'confirm_required',
            'propose nominated a proposal that requires operator confirmation before it is '
            'applied — confirm with the operator; on yes, apply the proposal '
            '(--opens apply_required)',
        )
    else:
        open_obligation(
            data, 'apply_required',
            'propose nominated a proposal — apply it (build, gate, commit-or-reset)',
        )


# Why a loop closes out: propose's terminal, or the operator's word (nsight-emit-event close-out).
PROPOSE_DONE = 'propose declared the loop done'
CLOSE_ASKED = 'the operator asked to close the loop out'


def _close_out(data, why=PROPOSE_DONE):
    """The loop is done (`why`: propose's terminal or the operator's word). The origin is
    measured against HEAD end to end first,
    when the session accepted an advance and HEAD has moved since the last such measurement;
    then the close-out review, when productive work landed since the last one; then nothing."""
    data['closing'] = why
    if data['advanced'] and data['accepted_since_e2e']:
        data['cycle_no'] += 1
        data['cycle'] = {'intent': CLOSEOUT_INTENT, 'domain': None, 'closes': [],
                         'candidate': None}
        open_obligation(
            data, 'verify_required',
            why + ' — measure the origin (ORIGIN:) against HEAD end to end, side by side, '
            'before the session closes out',
        )
    else:
        _open_review_if_owed(data)


def _open_review_if_owed(data):
    if data['productive_since_review']:
        open_obligation(
            data, 'review_required',
            data['closing'] + ' — run the close-out review of the session before stopping',
        )


def _record_e2e(data, verdict, outcome):
    """The close-out measurement landed. HEAD passing its gate goes on to the review when one
    is owed; HEAD failing it goes to the operator."""
    data['accepted_since_e2e'] = False
    data['e2e_report'] = outcome.get('_summary_pointer')
    if verdict == 'failed':
        open_obligation(
            data, 'confirm_required',
            'HEAD failed its gate in the end-to-end close-out measurement — ask the operator. '
            'Measure again (--opens verify_required), run the close-out review anyway '
            '(--opens review_required), or propose a fix (--opens propose_required)',
        )
    else:
        _open_review_if_owed(data)


_CONFIRM_OPENS = {
    'apply_required':   'operator confirmed — apply the proposal (build, gate, commit-or-reset)',
    'propose_required': 'operator confirmed — propose the next change',
    'discard_required': 'operator confirmed — discard the candidate (revert) and re-propose',
    # reverify_count is not reset, so a further REVERIFY escalates to the operator again.
    'verify_required':  'operator confirmed — re-verify the same committed candidate',
    'adversary_required': 'operator confirmed — audit the candidate and its verification again',
    'review_required':    'operator confirmed — run the close-out review again',
}

# The obligation types a confirm may open, in usage order. nsight-emit-event validates
# --opens against this before appending.
CONFIRM_TARGETS = tuple(_CONFIRM_OPENS)


def apply_confirm(data, outcome):
    # The operator answered yes to a confirm_required; `opens` names what it unblocks. A
    # missing or unrecognized target leaves confirm_required open. Opening propose_required with a
    # committed candidate in flight is the operator keeping that candidate — a held FLAG, a
    # re-verify escalation, a stopped audit: it is accepted above the floor.
    opens = outcome['opens']
    if opens not in _CONFIRM_OPENS:
        return
    cand = data['cycle']['candidate']
    if cand is not None and cand.get('failed'):
        # A failed baseline: re-verifying keeps the candidate, anything else drops it.
        if opens == 'verify_required':
            cand['failed'] = False
        else:
            data['cycle']['candidate'] = None
    elif opens == 'propose_required' and has_open(data, 'confirm_required'):
        _accept(data, moves_floor=False)
    close_obligations_of_type(data, 'confirm_required')
    if not has_open(data, opens):
        open_obligation(data, opens, _CONFIRM_OPENS[opens])


def apply_apply(data, outcome):
    o = outcome.get('outcome')
    if o == 'unresolved':
        return
    close_obligations_of_type(data, 'apply_required')
    if o == 'committed':
        # Committed is not accepted: an independent verify writes the verification record first.
        data['cycle']['candidate'] = {'commit': outcome.get('commit'), 'verified': False,
                                      'material': None}
        data['reverify_count'] = 0
        open_obligation(
            data, 'verify_required',
            'apply committed a candidate — verify it independently (re-run the gate/measure) '
            'before it can be accepted',
        )
    elif o == 'reset':
        # Nothing was committed; the loop continues rather than emptying the frontier.
        open_obligation(
            data, 'propose_required',
            'apply reset — the proposal could not reach a passing gate and was discarded; '
            "propose the next change (apply's report says why)",
        )


def apply_verify(data, outcome):
    # `failed` means the correctness gate failed, and only that. A correct but slower candidate
    # is `neutral` with a negative claim.material: the adversary decides a regression's fate.
    verdict = outcome.get('verdict')
    if verdict not in ('verified', 'neutral', 'failed'):
        return
    close_obligations_of_type(data, 'verify_required')
    if data['cycle']['intent'] == CLOSEOUT_INTENT:
        _record_e2e(data, verdict, outcome)
        return
    cand = data['cycle']['candidate']
    if verdict == 'failed':
        if _intent(data)['failed'] == 'confirm_required':
            # The candidate stays, marked failed: the operator's confirm may re-verify it.
            if cand is not None:
                cand['failed'] = True
            open_obligation(
                data, 'confirm_required',
                'the baseline failed — the starting state does not pass its own gate. The '
                'operator must decide: fix it first (--opens propose_required) or stop; never '
                'auto-fix a failed baseline',
            )
        else:
            data['cycle']['candidate'] = None
            open_obligation(
                data, 'discard_required',
                'verify found the candidate failed — discard it (revert it) and propose the '
                'next change',
            )
        return
    if cand is not None:
        cand['material'] = (outcome.get('claim') or {}).get('material')
        if verdict == 'verified':
            cand['verified'] = True
    level = outcome.get('evidence_level', '?')
    material = outcome.get('claim', {}).get('material', '?')
    open_obligation(
        data, 'adversary_required',
        f'verify produced a {verdict} claim (evidence_level: {level}, materiality: {material}) — '
        'adversary must audit whether the verification is adequate before it is accepted',
    )


ADVERSARY_VERDICTS = ('PASS', 'FLAG', 'REJECT', 'REVERIFY')


def apply_adversary(data, outcome):
    verdict = outcome.get('verdict')
    if verdict not in ADVERSARY_VERDICTS:
        return
    # Only an audit that drains its obligation records findings: an UNKNOWN verdict is
    # re-dispatched, and the re-run would raise them again.
    _record_findings(data['findings'], outcome)
    close_obligations_of_type(data, 'adversary_required')
    intent = data['cycle']['intent'] or DEFAULT_INTENT
    if verdict == 'FLAG' and _intent(data)['flag'] == 'confirm_required':
        open_obligation(
            data, 'confirm_required',
            f'the adversary FLAGged a {intent} candidate — a change to the gate is kept only on a '
            'clean PASS. The operator decides, reading the adversary report: keep it '
            '(--opens propose_required) or discard it (--opens discard_required)',
        )
    elif verdict in ('PASS', 'FLAG'):
        _accept(data, moves_floor=True)
        open_obligation(data, 'propose_required', 'candidate accepted — propose the next change')
    elif verdict == 'REVERIFY':
        # The verification, not the candidate, was inadequate: the same commit is re-measured,
        # and its void verification can no longer promote it.
        cand = data['cycle']['candidate']
        if cand is not None:
            cand['verified'] = False
        data['reverify_count'] += 1
        if data['reverify_count'] > MAX_REVERIFY:
            open_obligation(
                data, 'confirm_required',
                're-verification is still inadequate — the candidate is correct but cannot be '
                'measured to substantiate its claim. The operator decides: keep-and-propose '
                '(--opens propose_required), discard (--opens discard_required), or, once they '
                'have fixed what the verifications ran on, measure it again '
                '(--opens verify_required)',
            )
        else:
            open_obligation(
                data, 'verify_required',
                'adversary found the verification inadequate to its claim — re-verify the same '
                'committed candidate, collecting the missing evidence named in the adversary '
                'report (the commit is untouched; measure it again)',
            )
    else:  # REJECT
        open_obligation(
            data, 'discard_required',
            'adversary rejected the candidate — discard it (revert) and re-propose',
        )


def apply_discard(data, outcome):
    # The candidate was reverted; accepted commits above the floor stand.
    data['cycle']['candidate'] = None
    close_obligations_of_type(data, 'discard_required')
    open_obligation(data, 'propose_required', 'candidate discarded — propose the next change')


REVIEW_VERDICTS = ('accept', 'caution', 'reject')


def apply_review(data, outcome):
    # A known verdict closes review_required and opens nothing: the orchestrator stops or
    # reseeds. A review with no review_required open drained nothing and does not count.
    if outcome.get('verdict') not in REVIEW_VERDICTS or not has_open(data, 'review_required'):
        return
    data['review_report'] = outcome.get('_summary_pointer')
    close_obligations_of_type(data, 'review_required')
    data['productive_since_review'] = False
    data['reseed_available'] = True


def apply_reseed(data, outcome):
    # Effective once per completed review; any other reseed is inert.
    if not data['reseed_available']:
        return
    data['reseed_available'] = False
    open_obligation(
        data, 'propose_required',
        'the close-out review found changes worth making — propose the next change, reading '
        'the review report (REVIEW:) alongside the checkpoint evidence',
    )


def apply_close_out(data, outcome):
    # The operator's word in place of propose's terminal: the owed proposal is dropped and the
    # loop closes out. Inert unless a proposal is owed and no worker is on it.
    if not proposal_owed(data):
        return
    close_obligations_of_type(data, 'propose_required')
    data['cycle'] = {'intent': None, 'domain': None, 'closes': [], 'candidate': None}
    _close_out(data, CLOSE_ASKED)


_REROUTE_OPENS = {
    'propose_required':   'rerouted — propose the next change',
    'apply_required':     "rerouted — apply this cycle's proposal (build, gate, commit-or-reset)",
    'verify_required':    'rerouted — verify the committed candidate',
    'adversary_required': 'rerouted — audit the candidate and its verification',
    'discard_required':   'rerouted — discard the candidate (revert) and re-propose',
    'review_required':    'rerouted — run the close-out review of the session',
}

# The obligation types a reroute may open, in usage order.
REROUTE_TARGETS = tuple(_REROUTE_OPENS)

# The targets that act on the cycle's committed candidate, which a reroute to them keeps.
_ON_CANDIDATE = ('verify_required', 'adversary_required', 'discard_required')


def reroute_problem(opens, intent, candidate):
    """Why a reroute to `opens` has nothing to act on, given the cycle's `intent` and committed
    `candidate` (fold_frontier's cycle_intent and candidate), or None."""
    if opens not in _REROUTE_OPENS:
        return f'{opens!r} is not a reroute target ({", ".join(REROUTE_TARGETS)})'
    if opens == 'apply_required' and not intent:
        return 'no proposal is in flight to apply'
    if (opens in _ON_CANDIDATE and candidate is None
            and not (opens == 'verify_required' and intent == CLOSEOUT_INTENT)):
        return 'no committed candidate is in flight'
    return None


def apply_reroute(data, outcome):
    # The orchestrator's way out of the canal: whatever is open is set aside and the named
    # obligation opens. It decides nothing: no verdict, no acceptance, no checkpoint. A
    # candidate the target does not act on is dropped, as in a discard (its revert is the
    # orchestrator's, recorded as `reverted`).
    opens = outcome.get('opens')
    if reroute_problem(opens, data['cycle']['intent'], data['cycle']['candidate']):
        return
    for ob in list(data['open']):
        close_obligations_of_type(data, ob['type'])
    if opens not in _ON_CANDIDATE:
        data['cycle']['candidate'] = None
    open_obligation(data, opens, _REROUTE_OPENS[opens])


def apply_resolve(data, outcome):
    # The stuck-drain escape hatch: closes the named obligation and opens nothing.
    close_obligations_of_type(data, outcome.get('resolves', 'confirm_required'))


def apply_requeue(data, outcome):
    # A worker ended with no Stop (an API error, or the process exited while it ran): its
    # obligation goes back to pending, to resume or re-dispatch.
    agent_id = outcome['_agent_id']
    for ob in data['open']:
        if agent_id and ob.get('state') == 'running' and ob.get('agent_id') == agent_id:
            ob['state'] = 'pending'
            ob['agent_id'] = None


def apply_killed(data, outcome):
    # The operator stopped a worker: its obligation closes and confirm_required asks the
    # operator what follows — redo it (--opens <type>) or another move.
    agent_id = outcome['_agent_id']
    owned = [ob for ob in data['open']
             if agent_id and ob.get('state') == 'running' and ob.get('agent_id') == agent_id]
    if not owned:
        return
    ob_type = owned[0]['type']
    data['open'] = [ob for ob in data['open'] if ob is not owned[0]]
    open_obligation(
        data, 'confirm_required',
        f'the operator stopped {drain_target(ob_type)} (agent {agent_id}) while it worked '
        f'{ob_type} — ask the operator what to do next. Redo it (--opens {ob_type}), or open '
        'the obligation for the move they choose instead',
    )


def apply_dirty(data, outcome):
    # A role stopped twice with the branch or working tree not as its role leaves them: its
    # outcome is not recorded, its obligation closes, and confirm_required asks the operator
    # to inspect the tree before the move is redone.
    agent_id = outcome['_agent_id']
    ob_type = ROLE_OBLIGATION.get(outcome.get('of'))
    owned = [ob for ob in data['open'] if ob['type'] == ob_type
             and (not agent_id or ob.get('agent_id') in (agent_id, None))]
    if not owned:
        return
    data['open'] = [ob for ob in data['open'] if ob is not owned[0]]
    open_obligation(
        data, 'confirm_required',
        f'{outcome.get("of")} (agent {agent_id}) stopped with the tree not as its role leaves '
        f'it: {"; ".join(outcome.get("problems") or [])}. Its outcome was not recorded. Show '
        'the operator `git status` and `git log -3`, and ask what to do. Redo it once the tree '
        f'is restored (--opens {ob_type}), or open the obligation for the move they choose',
    )


def apply_dispatch(data, outcome):
    # A subagent was spawned to drain an obligation: the first open one of its type turns
    # 'running' under that agent. A dispatch with nothing to flip is ignored.
    ob_type = ROLE_OBLIGATION.get(outcome.get('of'))
    if not ob_type:
        return
    for ob in data['open']:
        if ob['type'] == ob_type:
            ob['state'] = 'running'
            ob['agent_id'] = outcome['_agent_id']
            break


# role → transition function. An event whose role is not here is inert.
TRANSITIONS = {
    'seed':      apply_seed,
    'propose':   apply_propose,
    'confirm':   apply_confirm,
    'apply':     apply_apply,
    'verify':    apply_verify,
    'adversary': apply_adversary,
    'discard':   apply_discard,
    'nsight-review': apply_review,
    'reseed':    apply_reseed,
    'close-out': apply_close_out,
    'reroute':   apply_reroute,
    'resolve':   apply_resolve,
    'requeue':   apply_requeue,
    'killed':    apply_killed,
    'dirty':     apply_dirty,
    'dispatch':  apply_dispatch,
}


# ── findings: the adversary's durable lessons ─────────────────────────────────
#
# An adversary record may carry `findings` (stop-adversary validates them): each entry is a
# NEW finding — {type, text, roles?, witness?, exemplar?} — or a CITATION of an earlier one —
# {cite: 'F-<n>'}. New findings are numbered F-1, F-2, ... in log order, so an id is
# deterministic and no agent invents one. A proposal names the findings it closes
# (`proposal.closes`); they close when that cycle is accepted.
#   coverage — a defect class the gate passes. Open ones are harden candidates for propose.
#   process  — how to do a thing correctly in this session. Open ones are injected into the
#              roles they address.

FINDING_TYPES = ('coverage', 'process')


def _record_findings(ledger, outcome):
    """Fold one adversary outcome's `findings` into the ledger: number new ones, count cites."""
    for f in outcome.get('findings') or []:
        if not isinstance(f, dict):
            continue
        if 'cite' in f:
            hit = ledger.get(f['cite'])
            if hit is not None:
                ledger[f['cite']] = dict(hit, cited=hit['cited'] + [outcome.get('_event_id')])
            continue
        fid = f'F-{len(ledger) + 1}'
        ledger[fid] = {'id': fid, 'type': f.get('type'), 'text': f.get('text'),
                       'roles': f.get('roles') or list(LOOP_ROLES),
                       'witness': f.get('witness'), 'exemplar': f.get('exemplar'),
                       'opened': outcome.get('_event_id'), 'cited': [], 'status': 'open',
                       'closed_by': None}


def _close_findings(ledger, ids, commit):
    for fid in ids or []:
        f = ledger.get(fid)
        if f is not None and f['status'] == 'open':
            ledger[fid] = dict(f, status='closed', closed_by=commit)


# The most open findings one listing shows; the rest are counted, most-cited first kept.
MAX_FINDINGS_SHOWN = 20


def format_findings(ledger, role=None, types=FINDING_TYPES):
    """The open findings of the given types addressed to `role` (all roles when None), one
    per line: '<id> [<type>] <text> (witness: … | exemplar: …; cited N×)', the most-cited
    MAX_FINDINGS_SHOWN in id order, then a count of the rest. '' when none."""
    shown = [f for f in ledger.values() if f['status'] == 'open' and f['type'] in types
             and (role is None or role in f['roles'])]
    keep = {f['id'] for f in sorted(shown, key=lambda f: -len(f['cited']))[:MAX_FINDINGS_SHOWN]}
    lines = []
    for f in shown:
        if f['id'] not in keep:
            continue
        extra = [f'{k}: {f[k]}' for k in ('witness', 'exemplar') if f.get(k)]
        if f['cited']:
            extra.append(f'cited {len(f["cited"])}×')
        lines.append(f"  {f['id']} [{f['type']}] {f['text']}" + (f" ({'; '.join(extra)})" if extra else ''))
    if len(shown) > len(keep):
        lines.append(f'  … and {len(shown) - len(keep)} more open, cited less often')
    return '\n'.join(lines)


# ── reading the event log ─────────────────────────────────────────────────────
#
# The session's workflow state is one append-only log, .nsight/events.jsonl, one JSON object
# per line. Each event records a fact: a subagent's resolved outcome, or an orchestrator
# move from nsight-emit-event. The frontier and the human trace are
# views derived by folding the log; nothing is cached.
#
# What an event is lives in _nsight_events (pydantic models), imported where an event is written;
# the readers keep a line by its stdlib mirror, _nsight_session_config.is_event. What a role's
# outcome holds is that role's: its stop-<role> hook checks the record before it is written, and
# a transition that cannot read an outcome folds it as inert (fold_frontier).


def event_problem(ev):
    """Why `ev` is not an event (_nsight_events), or None."""
    import _nsight_events
    return _nsight_events.problem(ev)


def read_events(root=None, rel=_nsight_session_config.EVENTS_REL):
    """Every event of the session's log, <root or git_root()>/.nsight/events.jsonl (or `rel`),
    read as every ledger reader reads it (_nsight_session_config.read_ledger): through plain
    directories, never through a symlink, a regular file of bounded size, keeping each line
    that is an event. A log that is not one reads as no events."""
    try:
        return _nsight_session_config.read_ledger(root if root is not None else git_root(), rel)
    except (_nsight_session_config.ConfigError, OSError):
        return []


def stop_target(data, ob_type, agent_id, drained_by, dispatched):
    """The open obligation a role Stop drains; or, when the Stop is stale and the fold treats it
    as inert, the reason, one of:
      - none of its type is open (a stray Stop, or one whose obligation is already drained);
      - its agent already drained an obligation (a finished worker that Claude Code resumed
        — e.g. when one of its background commands ended — and that re-reported its result);
      - its agent was dispatched, and every open obligation of its type is RUNNING under a
        different agent (a second worker dispatched for it: the first to stop is dropped).
    An agent's own RUNNING obligation is preferred, then a PENDING one (a requeued worker
    that came back). A Stop whose agent no dispatch event names drains the first open
    obligation of its type — ownership is only enforced between agents the log knows."""
    if agent_id in drained_by:
        return 'a repeated stop: its agent already drained an obligation'
    candidates = [ob for ob in data['open'] if ob['type'] == ob_type]
    if not candidates:
        return 'a stray stop: no %s is open' % ob_type
    if agent_id not in dispatched:
        return candidates[0]
    for ob in candidates:
        if ob.get('state') == 'running' and ob.get('agent_id') == agent_id:
            return ob
    for ob in candidates:
        if ob.get('state') != 'running' or not ob.get('agent_id'):
            return ob
    return ('its %s is running under another agent (%s), dispatched after it: its result is '
            'dropped' % (ob_type, candidates[0].get('agent_id')))


def _snapshot(data):
    """A copy of the fold state that a transition's changes do not reach, for rolling an event
    back. Transitions change obligations and the in-flight cycle and candidate in place, append
    to `kept`, and replace (never change) a finding or a kept entry; the other values they
    replace whole. `event_cycles`, `cycle_intents` and `ignored` are the fold's own and shared,
    not copied: a snapshot costs the open obligations and the findings' keys, not the log's
    length."""
    cycle = data['cycle']
    cand = cycle['candidate']
    return dict(data, open=[dict(ob) for ob in data['open']],
                cycle=dict(cycle, candidate=dict(cand) if isinstance(cand, dict) else cand),
                kept=list(data['kept']), findings=dict(data['findings']))


def fold_frontier(events):
    """Replay the event log through TRANSITIONS and return the session state, a pure function
    of the events. The state:
      open                — the open obligations
      last_checkpoint     — the floor: {'commit'} of the last verified acceptance
                            under an intent that moves it, or None
      kept                — accepted commits above the floor, oldest first, as
                            {'commit', 'intent', 'material'}; empties when the floor moves
      cycle_intent        — the in-flight cycle's intent (see proposal_intent); None before the
                            first proposal and after a terminal
      cycle_domain        — the knowledge domain the in-flight proposal named, or None
      candidate           — the cycle's committed candidate not yet accepted, {'commit',
                            'verified', 'material'}, or None
      findings            — the findings ledger, {id: finding}
      review_report       — the moved report of the latest completed close-out review, or None
      productive_since_review / reseed_available — the close-out bounds
      origin              — the first checkpoint, or the baseline when the operator kept it
                            unverified: {'commit'}, or None
      advanced            — an advance has been accepted this session
      e2e_report          — the moved report of the latest close-out measurement, or None
      cycle_no            — the cycle in flight: 0 is the baseline
      cycles_started      — proposals recorded after the baseline (the close-out is not one)
      last_proposal       — the latest recorded proposal's {'intent', 'domain'}, kept past the
                            close-out; None until the first, so the next proposal is turn zero
      event_cycles        — {event id: the cycle in flight once that event folded}; an event
                            the fold skips takes the cycle it arrived in
      cycle_intents       — {cycle number: the intent that opened it}; a cycle no proposal
                            opened is absent
      ignored             — {event id: why the fold treated it as inert}: a stale role Stop
                            (see stop_target), or an event whose fields have the wrong shape
    """
    data = _new_state()
    drained_by = set()     # agents whose Stop already drained an obligation
    dispatched = set()     # agents named by a dispatch event
    for ev in events:
        data['event_cycles'][ev['id']] = data['cycle_no']
        role = ev['role']
        fn = TRANSITIONS.get(role)
        if fn is None:
            continue
        outcome = ev['outcome']
        # An agent named by an id that is not a string is no agent.
        agent_id = ev.get('agent_id') if isinstance(ev.get('agent_id'), str) else None
        ob_type = ROLE_OBLIGATION.get(role)
        owned = None
        if ob_type:
            owned = stop_target(data, ob_type, agent_id, drained_by, dispatched)
            if isinstance(owned, str):
                data['ignored'][ev['id']] = owned
                continue
        elif role == 'dispatch':
            if agent_id in drained_by:
                continue  # a finished worker resumed: it owns nothing new
            if agent_id:
                dispatched.add(agent_id)
        # The transitions read the event's own id, agent and report pointer through the outcome.
        outcome = dict(outcome, _event_id=ev['id'], _agent_id=agent_id,
                       _summary_pointer=ev.get('summary_pointer'))
        # An event whose fields have the wrong shape (a claim that is not an object, a verdict
        # that is a list) folds as inert, as from the state before it: it never stops the fold,
        # which every hook runs.
        before = _snapshot(data)
        try:
            fn(data, outcome)
        except (AttributeError, TypeError, KeyError, ValueError):
            data.clear()
            data.update(before)
            data['ignored'][ev['id']] = 'its fields have the wrong shape'
            continue
        if owned is not None:
            if not any(ob is owned for ob in data['open']):
                agent = agent_id or owned.get('agent_id')
                if agent:
                    drained_by.add(agent)
            else:
                # The Stop drained nothing foldable: its worker is done, so the obligation goes
                # back to pending (a worker that ends without a Stop is reset by `requeue`).
                for ob in data['open']:
                    if ob['type'] == ob_type and ob['state'] == 'running':
                        ob['state'] = 'pending'
                        ob['agent_id'] = None
        data['event_cycles'][ev['id']] = data['cycle_no']
        if data['cycle']['intent']:
            data['cycle_intents'].setdefault(data['cycle_no'], data['cycle']['intent'])
    cycle = data.pop('cycle')
    data.pop('reverify_count')
    data.pop('accepted_since_e2e')
    data.pop('closing')
    data['cycle_intent'] = cycle['intent']
    data['cycle_domain'] = cycle['domain']
    data['candidate'] = cycle['candidate']
    return data


def render_trace(events):
    """Render the human-readable per-pass trace from the event log — the view
    nsight-review reads. A header, then one '### [c<cycle>] <ts> — <role>' block per event with
    its summary lines. The verdict and resolve headers branch on the event's role."""
    out = ['# Nsight AI Agent Session Trace']
    folded = fold_frontier(events)
    ignored = folded['ignored']
    cycles = folded['event_cycles']
    for ev in events:
        role = ev['role']
        ts = f'[c{cycles[ev["id"]]}] {ev["ts"]}'
        if ev['id'] in ignored:
            out.append(f'\n### {ts} — {role}  (ignored: {ignored[ev["id"]]})\n')
        elif role in ('adversary', 'nsight-review'):
            verdict = ev['outcome'].get('verdict', 'UNKNOWN')
            out.append(f'\n### {ts} — {role}  Verdict: {verdict}\n')
        elif role == 'resolve':
            resolves = ev['outcome'].get('resolves', '?')
            out.append(f'\n### {ts} — resolve [{resolves}]\n')
        else:
            out.append(f'\n### {ts} — {role}\n')
        out.extend(ev['summary'])
        # Surface the read-only report location so a reader (operator via
        # nsight-review, or the orchestrator relaying detail) can open the full
        # per-pass narrative.
        if ev.get('summary_pointer'):
            out.append(f'    report: {ev["summary_pointer"]}')
    return '\n'.join(out) + '\n'
