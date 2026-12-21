# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The notify broker: one per session, on the operator's host, between the agent and the operator's
mail server.

The agent asks for a message to be sent; the broker builds it from the operator's configuration
(config.py) and sends it (smtp.py). The recipient, the server and the sender are always the
configured ones: a request carries a subject and a body and nothing else. A session may send a
limited number (the configuration's max_messages), counted across restarts.
"""
import json
import threading
import time
from pathlib import Path

import nsight_credential
from nsightbrokers.wire import BadRequest
from nsight_notify import config as notify_config
from nsight_notify import smtp

REQUEST_KEYS = {"op", "subject", "html", "text"}
SUBJECT_AUDIT = 80


class NotifyBroker:
    def __init__(self, session, state_dir, load_config, sender=smtp.send):
        self.session = session
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)  # nsight-lint: ok state_dir is the host's
        self.load_config = load_config
        self.sender = sender
        self.lock = threading.Lock()

    # -- what nsightbrokers.server.serve calls: nothing to settle at start or stop at close --

    def settle_in_background(self):
        pass

    def close(self):
        pass

    # -- state ----------------------------------------------------------------------

    def sent(self):
        try:
            count = json.loads((self.state_dir / "sent.json").read_text())["count"]
            return count if isinstance(count, int) and count >= 0 else 0
        except (OSError, ValueError, KeyError, TypeError):
            return 0

    def _count(self, n):
        nsight_credential.write_atomic(self.state_dir / "sent.json", json.dumps({"count": n}), 0o600)

    def audit(self, **entry):
        entry = dict(entry, ts=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
        with open(self.state_dir / "audit.jsonl", "a") as log:
            log.write(json.dumps(entry, sort_keys=True) + "\n")

    def _config(self):
        try:
            cfg = self.load_config()
        except notify_config.NotifyConfigError as e:
            raise BadRequest(str(e))
        if cfg is None:
            raise BadRequest("operator email is not set up on this host: the operator runs "
                             "`%s`" % notify_config.FIX)
        return cfg

    # -- the wire ops -----------------------------------------------------------------

    def handle(self, request):
        op = request.get("op")
        if op == "describe":
            return self.describe()
        if op == "send":
            return self.send(request)
        raise BadRequest("unknown op %r" % (op,))

    def describe(self):
        try:
            cfg = self.load_config()
        except notify_config.NotifyConfigError:
            cfg = None
        maximum = (cfg or {}).get("max_messages", notify_config.DEFAULT_MAX_MESSAGES)
        return {"ok": True, "kind": "notify", "session": self.session,
                "configured": cfg is not None, "sent": self.sent(), "max_messages": maximum}

    def send(self, request):
        extra = set(request) - REQUEST_KEYS
        if extra:
            raise BadRequest("a send takes a subject and a body only (not %s)"
                             % ", ".join(sorted(extra)))
        with self.lock:
            cfg = self._config()
            try:
                message = smtp.build(cfg, request.get("subject"), html=request.get("html"),
                                     text=request.get("text"), session=self.session)
            except smtp.MailError as e:
                raise BadRequest(str(e))
            sent = self.sent()
            if sent >= cfg["max_messages"]:
                raise BadRequest("this session has sent its %d notifications; the operator "
                                 "raises the limit with `%s --max-messages`"
                                 % (cfg["max_messages"], notify_config.FIX))
            size = len(request.get("html") or request.get("text") or "")
            subject = request["subject"][:SUBJECT_AUDIT]
            try:
                self.sender(cfg, message)
            except smtp.MailError as e:
                self.audit(event="send", ok=False, subject=subject, bytes=size, error=str(e))
                return {"ok": False, "error": str(e)}
            self._count(sent + 1)
            self.audit(event="send", ok=True, subject=subject, bytes=size)
            return {"ok": True, "sent": sent + 1}
