# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""What the SubagentStart hooks hand a role: the knowledge domains and cycle intents, framed.

The knowledge tree (KNOWLEDGE_ROOT) and the intents tree (INTENTS_ROOT), a domain's manifest and
topics for a role, the framing and size cap every injected block shares (framed, CONTEXT_CAP),
and the in-flight cycle as the injection hooks see it (cycle_state).
"""
import json
import os
from pathlib import Path

import _nsight_fold
import _nsight_limits


# ── knowledge injection ───────────────────────────────────────────────────────
# Five SubagentStart hooks seed a loop role at start. The three that inject knowledge use these
# helpers, each with one kind of content:
#   inject-intent-contract   — the cycle intent's contract (propose: the intent menu)
#   inject-domain-knowledge  — the cycle domain's facts (propose: the domain survey)
#   inject-session-findings  — the adversary's open findings addressed to the role
# Claude Code caps each hook's additionalContext at 10,000 characters, measured per hook,
# and delivers every hook's value. Over the cap it saves the text to a file and injects only
# the path plus a 2,000-character preview, and never asks the model to read the file, so a
# role silently loses most of its facts. The hooks and the session-start inventory share
# these helpers so the size the inventory warns about is the size a hook actually injects.
# Hooks run in parallel and their values arrive in no promised order: every block is framed
# so it reads on its own.

CONTEXT_CAP = 10_000

# Baked locations; overridable for tests via NSIGHT_KNOWLEDGE_ROOT and NSIGHT_INTENTS_ROOT. The
# knowledge root holds only domains. The intent packs are the engine's own contract text for
# the INTENTS table and live in a tree of their own.
KNOWLEDGE_ROOT = Path(os.environ.get('NSIGHT_KNOWLEDGE_ROOT', '/usr/local/share/nsight/knowledge'))
INTENTS_ROOT = Path(os.environ.get('NSIGHT_INTENTS_ROOT', '/usr/local/share/nsight/intents'))

# The role that chooses a cycle's intent and domain, and so is handed the means to choose
# rather than any intent's contract or domain's facts.
DECIDING_ROLE = _nsight_fold.LOOP_ROLES[0]

# The roles that act on a proposal and are seeded with its intent and domain. nsight-review drains
# review_required but is seeded with no intent or domain; nsight-notify is outside the loop.
ACTING_ROLES = _nsight_fold.LOOP_ROLES[1:]

# The kinds of claim a verification record makes (stop-verify); a domain's `claim_evidence`
# keys them.
CLAIM_KINDS = ('correctness', 'objective', 'baseline', 'coverage')


def context_len(text):
    """Length as Claude Code measures it: JavaScript string length (UTF-16 code units)."""
    return len(text.encode('utf-16-le')) // 2


def _plain_name(name):
    return (bool(name) and name not in ('.', '..') and '/' not in name and '\\' not in name)


def topic_path(domain_dir, topic):
    """The file a manifest topic names, or None if the name is malformed. A plain name is
    <topic>.md in the domain's own directory; `<domain>/<topic>` is a topic of another installed
    domain, so domains share a topic instead of copying it. Both segments are plain names and
    the other domain is a sibling directory, so a manifest cannot read outside the knowledge
    root."""
    if not isinstance(topic, str):
        return None
    if '/' not in topic:
        return domain_dir / f'{topic}.md' if _plain_name(topic) else None
    other, _, name = topic.partition('/')
    if not (_plain_name(other) and _plain_name(name)) :
        return None
    return domain_dir.parent / other / f'{name}.md'


def domain_topic_texts(domain_dir, topics):
    """(path, text) for each mapped topic that exists and is non-empty, in manifest order. A
    file named twice — `x` and `<own domain>/x`, or a repeat — is read once, at its first
    mention."""
    out, seen = [], set()
    for topic in topics:
        path = topic_path(domain_dir, topic)
        if path is None or path.resolve() in seen:
            continue
        seen.add(path.resolve())
        try:
            text = path.read_text().strip()
        except Exception:
            continue
        if text:
            out.append((path, text))
    return out


def read_manifest(d):
    """A pack directory's manifest.json as a dict, or {} if missing or unreadable."""
    try:
        manifest = json.loads((d / 'manifest.json').read_text())
        return manifest if isinstance(manifest, dict) else {}
    except Exception:
        return {}


def manifest_topics(mapping, role):
    """The topic list a {role: [topics]} mapping names for a role; [] for anything else."""
    topics = mapping.get(role, []) if isinstance(mapping, dict) else []
    return [t for t in topics if isinstance(t, str)] if isinstance(topics, list) else []


def domain_topics(manifest, role, intent):
    """The topics a domain manifest hands a role in a cycle of `intent`: its `roles` topics,
    then the topics its `intents` map adds for that intent and role, without repeats."""
    topics = manifest_topics(manifest.get('roles'), role)
    intents = manifest.get('intents')
    extra = manifest_topics(intents.get(intent) if isinstance(intents, dict) and intent
                            else None, role)
    return topics + [t for t in extra if t not in topics]


def is_abstract(manifest):
    """True for a base domain: one whose topics other domains name as `<base>/<topic>`, and
    that no cycle runs under. It is never offered to propose, and a cycle naming it gets no
    facts."""
    return manifest.get('abstract') is True


def installed_domains():
    """Every domain directory under the knowledge root, sorted by name; [] when unreadable."""
    try:
        return sorted(p for p in KNOWLEDGE_ROOT.iterdir() if p.is_dir())
    except Exception:
        return []


def domains_built_on(base):
    """The names of the selectable domains whose manifests name a topic of `base`, sorted."""
    prefix = base.lower() + '/'
    out = []
    for d in installed_domains():
        manifest = read_manifest(d)
        if is_abstract(manifest):
            continue
        maps = [manifest.get('roles')] + list((manifest.get('intents') or {}).values()
                                              if isinstance(manifest.get('intents'), dict)
                                              else [])
        topics = [t for m in maps if isinstance(m, dict) for ts in m.values()
                  if isinstance(ts, list) for t in ts if isinstance(t, str)]
        if any(t.lower().startswith(prefix) for t in topics):
            out.append(d.name.lower())
    return out


def domain_dir(domain):
    """The directory a domain name resolves to, or None if it does not name one plain
    directory directly under the knowledge root. The name comes from a proposal — model-
    authored text — so it is never interpolated into a path unchecked: a name holding a
    separator or '..' would otherwise read files outside the tree. Matched case-insensitively,
    since a proposal's domain is lowercased when recorded."""
    if not _plain_name(domain):
        return None
    try:
        for cand in sorted(KNOWLEDGE_ROOT.iterdir()):
            if cand.is_dir() and cand.name.lower() == domain.lower():
                return cand
    except Exception:
        return None
    return None


def intent_dir(intent):
    """<intents root>/<intent>/ for an intent in INTENTS or the close-out measurement, or
    None. The name is checked against those, never interpolated unchecked."""
    if intent not in _nsight_fold.INTENTS and intent != _nsight_fold.CLOSEOUT_INTENT:
        return None
    d = INTENTS_ROOT / intent
    return d if d.is_dir() else None


def framed(label, purpose, body, sources=()):
    """One injected block: a BEGIN line naming what it is and who it is for, the files it was
    read from (relative to the knowledge or intents root that holds them), the body, and an END
    line naming it again, so a role can tell where each hook's content starts and stops however
    the hooks' values are ordered."""
    lines = [f'===== BEGIN {label} — {purpose} =====']
    if sources:
        root = next((r for r in (KNOWLEDGE_ROOT, INTENTS_ROOT)
                     if all(p.is_relative_to(r) for p in sources)), None)
        if root is None:
            lines.append('Sources: ' + ', '.join(str(p) for p in sources))
        else:
            lines.append(f'Sources, under {root}/: '
                         + ', '.join(str(p.relative_to(root)) for p in sources))
    return '\n'.join(lines) + '\n\n' + body.strip() + f'\n\n===== END {label} ====='


def _topics_text(label, purpose, topic_texts):
    return framed(label, purpose, '\n\n---\n\n'.join(t for _, t in topic_texts),
                  [p for p, _ in topic_texts])


def topics_block(label, purpose, topic_texts, too_large):
    """The framed topics, or — when they would exceed the cap — the framed list of their
    files to read, introduced by `too_large`. '' when there are no topics."""
    if not topic_texts:
        return ''
    paths = [p for p, _ in topic_texts]
    block = _topics_text(label, purpose, topic_texts)
    if context_len(block) <= CONTEXT_CAP:
        return block
    return framed(label, purpose, too_large + ' Read each of these files in full before you '
                  'start, in this order:\n\n' + '\n'.join(f'- {p}' for p in paths))


def _domain_label(domain, role):
    return f'{domain} domain knowledge', f'facts for the {role} role this cycle'


def domain_knowledge_block(domain, role, topic_texts):
    """The block seeding `role` with `domain`'s topics, or '' when there are none."""
    return topics_block(*_domain_label(domain, role), topic_texts,
                        f'Your {domain} domain facts are too large to inject here.')


def domain_knowledge_len(domain, role, topic_texts):
    """The length of the block seeding `role` with `domain`'s topics in full — over
    CONTEXT_CAP, the role is handed the file list instead."""
    return context_len(_topics_text(*_domain_label(domain, role), topic_texts))


def cycle_state():
    """The in-flight cycle as folded from the event log: {'domain', 'intent'} the current
    proposal named ('' for either when there is none, or no log yet), {'last_domain',
    'last_intent'} the latest recorded proposal named, kept past a close-out ('' likewise),
    'refused' — the reason the latest propose was refused ('' unless it was) — the 'findings'
    ledger ({} when none), and 'max_cycles' (the host record's cycle limit, None for none) with
    'cycles_started'. Fail-open: an unreadable log reads as no cycle."""
    try:
        root = _nsight_fold.git_root()
        events = _nsight_fold.read_events(root)
        folded = _nsight_fold.fold_frontier(events)
        last = next((ev for ev in reversed(events) if ev['role'] == 'propose'
                     and ev.get('id') not in folded['ignored']), {})
        refused = (last.get('outcome') or {}).get('refused')
        proposal = folded['last_proposal'] or {}
        return {'domain': folded.get('cycle_domain') or '',
                'intent': folded.get('cycle_intent') or '',
                'last_domain': proposal.get('domain') or '',
                'last_intent': proposal.get('intent') or '',
                'refused': refused if isinstance(refused, str) else '',
                'findings': folded.get('findings') or {},
                'max_cycles': _nsight_limits.host_limits(root).get('max_cycles'),
                'cycles_started': folded.get('cycles_started') or 0}
    except Exception:
        return {'domain': '', 'intent': '', 'last_domain': '', 'last_intent': '', 'refused': '',
                'findings': {}, 'max_cycles': None, 'cycles_started': 0}
