# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A hook's stdin and stdout: the payload it reads and the replies it prints.

The payload (hook_payload) and its firing role (payload_role), an additionalContext reply
(emit_context) and a PreToolUse refusal (deny). Stdlib only, importing no other library module,
so a hook that needs nothing else loads nothing else.
"""
import json
import sys


def hook_payload():
    """The hook's stdin payload as a dict; {} when it is missing or malformed."""
    try:
        payload = json.load(sys.stdin)
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def payload_role(payload):
    """The firing role: the payload's agent_type (Claude Code and Codex both name it so), or ''."""
    v = payload.get('agent_type')
    return v if isinstance(v, str) else ''


def emit_context(payload, default_event, blocks):
    """Print the non-empty blocks as the hook's additionalContext; nothing when none."""
    blocks = [b for b in blocks if b]
    if not blocks:
        return
    event = payload.get('hook_event_name') or default_event
    print(json.dumps({'hookSpecificOutput': {'hookEventName': event,
                                             'additionalContext': '\n\n'.join(blocks)}}))


def deny(reason):
    """Print a PreToolUse refusal of the call, with `reason` as what the model reads."""
    print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',
                                             'permissionDecision': 'deny',
                                             'permissionDecisionReason': reason}}))
