# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Reads token usage out of a model response as it is relayed: Anthropic Messages or OpenAI
Responses, streamed (SSE) or as one JSON body. Pure: no I/O, no network, no logging, stdlib only.
Field access is tolerant (unknown events and keys are ignored) and `feed` never raises.

Buckets are disjoint: each token is in exactly one. Anthropic reports `input_tokens` as the
uncached input already; OpenAI's `input_tokens` includes the cached and cache-write tokens, so
those are subtracted (floor 0). Anthropic's `message_delta` usage is cumulative (server tools
grow the input and cache counts after `message_start`): each field it carries is kept as the larger
of the two values.

A provider may also report the response's cost as `usage.cost` (USD): it is read as `Measured.cost`,
the largest valid value seen, never as a bucket. Invalid values (non-finite, negative, bool, string,
over MAX_RESPONSE_COST) mean no cost.
"""
import json
from dataclasses import dataclass

BUCKETS = {
    "anthropic": ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h"),
    "openai": ("input", "cache_read", "cache_write", "output"),
}
MAX_LINE = 1 << 20
MAX_BODY = 8 << 20
MAX_RESPONSE_COST = 1e4


@dataclass
class Measured:
    model: str
    buckets: dict
    complete: bool
    cost: "float | None" = None


def _cost(v):
    """A reported cost: a finite real, not a bool, in [0, MAX_RESPONSE_COST]; else None."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    if not 0 <= v <= MAX_RESPONSE_COST:   # False for NaN; bounds inf and huge ints too
        return None
    return float(v)


def _num(v):
    """A non-negative int from a JSON number; None for bool, NaN, inf, negatives, non-numbers."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v if v >= 0 else None
    if isinstance(v, float) and v == v and v not in (float("inf"), float("-inf")) and v >= 0:
        return int(v)
    return None


def _dict(v):
    return v if isinstance(v, dict) else {}


class UsageTap:
    def __init__(self, fmt, content_type):
        self.fmt = fmt if fmt in BUCKETS else "anthropic"
        ctype = str(content_type or "").strip().lower()
        self.sse = ctype.startswith("text/event-stream")
        # A response that states no content type (the Codex ChatGPT-login backend streams with
        # none) is read both ways: the SSE parser runs as it streams, and a copy of the body (up
        # to MAX_BODY) is kept to parse as JSON when no SSE event was seen.
        self._both = not ctype
        self._raw = bytearray()
        self._raw_over = False   # both ways: the body outgrew MAX_BODY, so no JSON copy is kept
        self._saw_event = False  # both ways: an SSE `data:` event was read, so it is a stream
        self._line_over = False  # both ways: an SSE line outgrew MAX_LINE
        self.unparsed = False
        self._buf = bytearray()
        self._skipping = False   # inside an oversized SSE line, dropping until its newline
        self._stopped = False    # JSON body over MAX_BODY: no more buffering
        self._model = None
        self._usage = None       # buckets seen so far, or None when no usage was seen
        self._cost = None        # the largest valid usage.cost seen, or None
        self._event = ""
        self.final = False       # the stream's last usage-bearing event was seen

    # ---- input ----

    def feed(self, chunk):
        try:
            if self._stopped or not chunk:
                return
            if self.sse or self._both:
                if self._both and not self._saw_event and not self._raw_over:
                    self._raw += chunk
                    if len(self._raw) > MAX_BODY:
                        self._raw, self._raw_over = bytearray(), True
                self._feed_sse(bytes(chunk))
            else:
                self._buf += chunk
                if len(self._buf) > MAX_BODY:
                    self._buf = bytearray()
                    self._stopped = True
                    self.unparsed = True
        except Exception:
            self.unparsed = True

    def _feed_sse(self, chunk):
        while chunk:
            nl = chunk.find(b"\n")
            if nl < 0:
                if not self._skipping:
                    self._buf += chunk
                    if len(self._buf) > MAX_LINE:
                        self._buf = bytearray()
                        self._skipping = True
                        self._overflow()
                return
            part, chunk = chunk[:nl], chunk[nl + 1:]
            if self._skipping:
                self._skipping = False
                continue
            self._buf += part
            line, self._buf = bytes(self._buf), bytearray()
            if len(line) > MAX_LINE:
                self._overflow()
                continue
            self._line(line)

    def _overflow(self):
        """An SSE line outgrew MAX_LINE: unparsed, unless the body may be one long JSON line."""
        if self._both:
            self._line_over = True
        else:
            self.unparsed = True

    def _line(self, line):
        line = line.rstrip(b"\r")
        if line.startswith(b"event:"):
            self._event = line[6:].strip().decode("utf-8", "replace")
            return
        if not line.startswith(b"data:"):
            return
        try:
            obj = json.loads(line[5:].strip())
        except ValueError:
            return
        if not isinstance(obj, dict):
            return
        self._saw_event = True
        self._raw, self._raw_over = bytearray(), False  # a stream: the JSON copy is not needed
        kind = obj.get("type")
        if not isinstance(kind, str):
            kind = self._event
        if self.fmt == "anthropic":
            self._anthropic_event(kind, obj)
        else:
            self._openai_event(kind, obj)

    # ---- Anthropic ----

    def _anthropic_event(self, kind, obj):
        if kind == "message_start":
            msg = _dict(obj.get("message"))
            if isinstance(msg.get("model"), str):
                self._model = msg["model"]
            self._anthropic_usage(msg.get("usage"))
        elif kind == "message_delta":
            self._anthropic_delta(obj.get("usage"))
        elif kind == "message_stop":
            self.final = True

    @staticmethod
    def _anthropic_fields(usage):
        """The buckets USAGE reports, mapped; a field it omits is absent. The cache-write total
        is "cache_write" (cache_creation_input_tokens, else the sum of the 5m/1h split); the split,
        when given, is "cache_write_5m"/"cache_write_1h" (placed by `_place_cache_write`)."""
        n = lambda k: _num(usage.get(k))  # noqa: E731
        got = {"input": n("input_tokens"), "output": n("output_tokens"),
               "cache_read": n("cache_read_input_tokens"), "cache_write": n("cache_creation_input_tokens")}
        creation = _dict(usage.get("cache_creation"))
        w5 = _num(creation.get("ephemeral_5m_input_tokens"))
        w1 = _num(creation.get("ephemeral_1h_input_tokens"))
        if w5 is not None or w1 is not None:
            got["cache_write_5m"], got["cache_write_1h"] = w5 or 0, w1 or 0
            if got["cache_write"] is None:
                got["cache_write"] = got["cache_write_5m"] + got["cache_write_1h"]
        return {k: v for k, v in got.items() if v is not None}

    @staticmethod
    def _place_cache_write(got, total, held_1h):
        """Set the disjoint 5m/1h buckets in GOT so they sum to TOTAL: the 1h part is GOT's split
        when it has one, else HELD_1H, never above TOTAL; the remainder is 5m."""
        w1 = min(got.get("cache_write_1h", held_1h), total)
        got["cache_write_5m"], got["cache_write_1h"] = total - w1, w1

    def _note_cost(self, usage):
        c = _cost(usage.get("cost"))
        if c is not None and (self._cost is None or c > self._cost):
            self._cost = c

    def _anthropic_usage(self, usage):
        usage = _dict(usage)
        if not usage:
            return
        self._note_cost(usage)
        got = self._anthropic_fields(usage)
        if "cache_write" in got:
            self._place_cache_write(got, got.pop("cache_write"), 0)
        keep = (self._usage or {}).get("output", 0)
        self._usage = {k: got.get(k, 0) for k in BUCKETS["anthropic"]}
        self._usage["output"] = max(self._usage["output"], keep)

    def _anthropic_delta(self, usage):
        """message_delta usage is cumulative: each field it carries replaces a smaller one held.
        The cache-write total is the larger of the held and the delta's; a split the delta gives
        replaces the held one, clamped to that total."""
        usage = _dict(usage)
        self._note_cost(usage)
        got = self._anthropic_fields(usage) if usage else {}
        if not got:
            return
        if self._usage is None:
            self._usage = dict.fromkeys(BUCKETS["anthropic"], 0)
        held = self._usage
        if "cache_write" in got:
            total = max(held["cache_write_5m"] + held["cache_write_1h"], got.pop("cache_write"))
            self._place_cache_write(got, total, held["cache_write_1h"])
            held["cache_write_5m"], held["cache_write_1h"] = got.pop("cache_write_5m"), got.pop("cache_write_1h")
        for k, v in got.items():
            held[k] = max(held[k], v)

    # ---- OpenAI ----

    def _openai_event(self, kind, obj):
        if kind in ("response.created", "response.completed", "response.incomplete", "response.failed"):
            resp = _dict(obj.get("response"))
            if isinstance(resp.get("model"), str):
                self._model = resp["model"]
            self._openai_usage(resp.get("usage"))
            if kind != "response.created":
                self.final = True

    def _openai_usage(self, usage):
        usage = _dict(usage)
        if not usage:
            return
        self._note_cost(usage)
        first = lambda *ks: next((n for n in (_num(usage.get(k)) for k in ks) if n is not None), 0)  # noqa: E731
        total = first("input_tokens", "prompt_tokens")
        details = _dict(usage.get("input_tokens_details")) or _dict(usage.get("prompt_tokens_details"))
        cached = _num(details.get("cached_tokens")) or 0
        write = _num(usage.get("cache_write_input_tokens"))
        if write is None:
            write = _num(details.get("cache_write_tokens")) or 0
        self._usage = {"input": max(total - cached - write, 0), "cache_read": cached,
                       "cache_write": write, "output": first("output_tokens", "completion_tokens")}

    # ---- result ----

    def result(self, complete):
        """The Measured usage, or None when none was seen. A JSON body that does not parse sets
        `unparsed` only when COMPLETE: a cut-off body is incomplete, not unreadable."""
        try:
            if self._both:
                self._settle_both()
                if not self._saw_event and not self._raw_over:
                    self._buf, self._raw = self._raw, bytearray()
                    self._json_body(complete)
            elif not self.sse and not self._stopped:
                self._json_body(complete)
            if self._usage is None:
                return None
            return Measured(self._model or "unknown",
                            {k: int(self._usage.get(k, 0)) for k in BUCKETS[self.fmt]},
                            bool(complete), self._cost)
        except Exception:
            self.unparsed = True
            return None

    def _settle_both(self):
        """No content type: the body was an SSE stream if an event was read, else it is judged as
        JSON. A line over MAX_LINE or a body over MAX_BODY that is no stream is unparsed."""
        if self._saw_event:
            if self._line_over:
                self.unparsed = True
        elif self._raw_over:
            self.unparsed = True

    def _json_body(self, complete):
        if not self._buf:
            return
        try:
            obj = json.loads(bytes(self._buf))
        except ValueError:
            if complete:
                self.unparsed = True
            return
        finally:
            self._buf = bytearray()
        if not isinstance(obj, dict):
            return
        if isinstance(obj.get("model"), str):
            self._model = obj["model"]
        if self.fmt == "anthropic":
            self._anthropic_usage(obj.get("usage"))
        else:
            self._openai_usage(obj.get("usage"))
