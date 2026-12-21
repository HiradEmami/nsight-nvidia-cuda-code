# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The session's event log, .nsight/events.jsonl: what an event is.

One JSON object per line. `Event` is an event as a writer makes it and the log is read: every
field it must have, nothing else, each of its type (`new` builds one with its id and time).
What an outcome holds is its role's: the role's stop-<role> hook checks the record before it
is written.

The agent image installs pydantic for the hooks. The host does not import this module:
_nsight_session_config, which also runs on the host, writes its config events in the same shape,
and tests/test_nsight_events.py holds them to `Event`.
"""
import uuid
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

Text = Field(default=None, min_length=1)


class Event(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    id: str = Field(pattern=r"^[0-9a-f]{8}$")
    ts: str = Field(pattern=r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")  # UTC, to the second
    # Who the event is: a role's Stop (propose, apply, ...), or an orchestrator or hook event
    # (seed, dispatch, requeue, config, ...).
    role: str = Field(min_length=1)
    outcome: dict[str, Any]
    summary: list[str]  # the trace's lines for it
    # The Claude Code agent the event is about: the role that stopped, or the worker dispatched,
    # requeued, released (killed) or found with a dirty tree.
    agent_id: str | None = Text
    # Where the role's report was moved (.nsight/summaries/<NNNN>-<role>.md).
    summary_pointer: str | None = Text


def problem(value):
    """Why `value` is not an event, or None."""
    if not isinstance(value, dict):
        return "not a JSON object"
    try:
        Event.model_validate(value)
    except ValidationError as e:
        first = e.errors()[0]
        where = ".".join(str(p) for p in first["loc"])
        return "%s: %s" % (where, first["msg"]) if where else first["msg"]
    return None


def new(outcome, summary, role, agent_id=None, summary_pointer=None):
    """A new event, as a dict for the log: with its id and the time now. ValueError when what is
    given does not make one."""
    try:
        event = Event(id=uuid.uuid4().hex[:8],
                      ts=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                      outcome=outcome, summary=summary, role=role,
                      agent_id=agent_id, summary_pointer=summary_pointer)
    except ValidationError as e:
        raise ValueError("not an event: %s" % e.errors()[0]["msg"]) from None
    return event.model_dump(exclude_none=True)
