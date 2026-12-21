# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A broker's job records: state_dir/jobs/jNNNN.json, one per job, in the broker's own state
dir (never the agent's clone).

load_tolerant answers None for a missing, unreadable or garbled
record, and for anything but a job id (nsight_jobs.JOB_ID_RE) without touching the disk. The
record's shape is the broker's (nsightbrokers.broker).
"""
import json

from .validate import JOB_ID_RE


def record_path(state_dir, job_id):
    """The record of job_id (not checked: the caller's id is one it allocated or checked)."""
    return state_dir / "jobs" / ("%s.json" % job_id)


def record_paths(state_dir):
    """Every file in the records dir named like a record (j*.json), sorted; none if the dir
    is missing. The name of each is not checked against JOB_ID_RE: the caller does."""
    return sorted((state_dir / "jobs").glob("j*.json"))


def load_tolerant(state_dir, job_id):
    if not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id):
        return None
    path = record_path(state_dir, job_id)
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


