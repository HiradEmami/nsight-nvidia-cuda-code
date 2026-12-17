#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""harness/images/proxy/usage_tap.py: the pure usage parsers."""
import json
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "harness/images/proxy"))
import usage_tap  # noqa: E402

SSE = "text/event-stream"


def sse(*events):
    return "".join(f"event: {n}\ndata: {json.dumps(d)}\n\n" for n, d in events).encode()


def anthropic_stream(creation=None, **usage):
    u = {"input_tokens": 120, "cache_read_input_tokens": 4000, "output_tokens": 1}
    u.update(usage)
    if creation is not None:
        u["cache_creation"] = creation
    return sse(
        ("message_start", {"type": "message_start", "message": {"model": "claude-x", "usage": u}}),
        ("content_block_delta", {"type": "content_block_delta", "delta": {"text": "hi"}}),
        ("message_delta", {"type": "message_delta", "usage": {"output_tokens": 55}}),
        ("message_delta", {"type": "message_delta", "usage": {"output_tokens": 80}}),
        ("message_stop", {"type": "message_stop"}),
    )


def openai_stream(usage):
    return sse(
        ("response.created", {"type": "response.created", "response": {"model": "gpt-x"}}),
        ("response.output_text.delta", {"type": "response.output_text.delta", "delta": "hi"}),
        ("response.completed", {"type": "response.completed",
                                "response": {"model": "gpt-x", "usage": usage}}),
    )


class UsageTapTest(unittest.TestCase):
    def run_tap(self, fmt, ctype, data, complete=True, step=None):
        tap = usage_tap.UsageTap(fmt, ctype)
        if step:
            for i in range(0, len(data), step):
                tap.feed(data[i:i + step])
        else:
            tap.feed(data)
        return tap, tap.result(complete)

    def test_anthropic_stream_with_cache_and_thinking(self):
        data = anthropic_stream(cache_creation_input_tokens=400,
                                creation={"ephemeral_5m_input_tokens": 300,
                                          "ephemeral_1h_input_tokens": 100})
        _, m = self.run_tap("anthropic", SSE, data)
        self.assertEqual(m.model, "claude-x")
        self.assertTrue(m.complete)
        self.assertEqual(m.buckets, {"input": 120, "cache_read": 4000, "cache_write_5m": 300,
                                     "cache_write_1h": 100, "output": 80})

    def test_anthropic_cache_creation_total_without_breakdown_counts_as_5m(self):
        data = anthropic_stream(cache_creation_input_tokens=400)
        _, m = self.run_tap("anthropic", SSE, data)
        self.assertEqual(m.buckets["cache_write_5m"], 400)
        self.assertEqual(m.buckets["cache_write_1h"], 0)

    def test_anthropic_json_body(self):
        body = json.dumps({"model": "claude-y", "usage": {
            "input_tokens": 10, "output_tokens": 20, "cache_read_input_tokens": 5,
            "cache_creation": {"ephemeral_5m_input_tokens": 1, "ephemeral_1h_input_tokens": 2}}}).encode()
        _, m = self.run_tap("anthropic", "application/json", body)
        self.assertEqual(m.model, "claude-y")
        self.assertEqual(m.buckets, {"input": 10, "output": 20, "cache_read": 5,
                                     "cache_write_5m": 1, "cache_write_1h": 2})

    def test_openai_stream_subtracts_cached_and_cache_write_from_input(self):
        data = openai_stream({"input_tokens": 1000, "input_tokens_details": {"cached_tokens": 600},
                              "cache_write_input_tokens": 100, "output_tokens": 50})
        _, m = self.run_tap("openai", SSE, data)
        self.assertEqual(m.model, "gpt-x")
        self.assertEqual(m.buckets, {"input": 300, "cache_read": 600, "cache_write": 100,
                                     "output": 50})

    def test_openai_json_body(self):
        body = json.dumps({"model": "gpt-y", "usage": {"prompt_tokens": 10, "completion_tokens": 4,
                                                       "input_tokens_details": {"cached_tokens": 3}}}).encode()
        _, m = self.run_tap("openai", "application/json; charset=utf-8", body)
        self.assertEqual(m.buckets, {"input": 7, "cache_read": 3, "cache_write": 0, "output": 4})
        body = json.dumps({"model": "g", "usage": {"input_tokens": 2,
                                                   "input_tokens_details": {"cached_tokens": 9},
                                                   "output_tokens": 1}}).encode()
        _, m = self.run_tap("openai", "application/json", body)
        self.assertEqual(m.buckets["input"], 0)

    def test_a_response_with_no_content_type_is_measured_as_a_stream_or_as_json(self):
        # chatgpt.com sends the Codex stream with no Content-Type header at all
        usage = {"input_tokens": 18, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 5}
        stream = openai_stream(usage)
        body = json.dumps({"model": "gpt-y", "usage": usage}).encode()
        for ctype in ("", None, "  "):
            for step in (None, 1, 7):
                tap, m = self.run_tap("openai", ctype, stream, step=step)
                self.assertEqual(m.buckets, {"input": 18, "cache_read": 0, "cache_write": 0, "output": 5})
                self.assertEqual(m.model, "gpt-x")
                self.assertFalse(tap.unparsed)
                _, m = self.run_tap("openai", ctype, b"\n \r\n" + stream, step=step)
                self.assertEqual(m.buckets["output"], 5)
                tap, m = self.run_tap("openai", ctype, body, step=step)
                self.assertEqual(m.buckets["output"], 5)
                self.assertFalse(tap.unparsed)

    def test_an_anthropic_stream_with_no_content_type_is_read_too(self):
        _, m = self.run_tap("anthropic", "", anthropic_stream(), step=3)
        _, stated = self.run_tap("anthropic", SSE, anthropic_stream())
        self.assertEqual(m.buckets, stated.buckets)

    def test_a_response_with_no_content_type_that_is_neither_sse_nor_json_is_unparsed_when_complete(self):
        for body in (b"<html>bad gateway</html>", b"not json"):
            tap, m = self.run_tap("openai", "", body, complete=True)
            self.assertIsNone(m)
            self.assertTrue(tap.unparsed)
            tap, m = self.run_tap("openai", "", body, complete=False)
            self.assertIsNone(m)
            self.assertFalse(tap.unparsed)

    def test_a_text_body_that_starts_like_an_sse_field_is_still_unparsed_with_no_content_type(self):
        for body in (b"error: upstream failed", b"invalid request", b"retry later", b"data is unavailable"):
            for step in (None, 1):
                tap, m = self.run_tap("openai", "", body, complete=True, step=step)
                self.assertIsNone(m, body)
                self.assertTrue(tap.unparsed, body)

    def test_an_sse_stream_cut_before_any_usage_with_no_content_type_is_not_unparsed(self):
        data = sse(("response.created", {"type": "response.created", "response": {"model": "gpt-x", "usage": None}}),
                   ("response.output_text.delta", {"type": "response.output_text.delta", "delta": "hi"}))
        tap, m = self.run_tap("openai", "", data, complete=False)
        self.assertIsNone(m)
        self.assertFalse(tap.unparsed)
        tap, m = self.run_tap("openai", "", data[:20], complete=False)
        self.assertIsNone(m)
        self.assertFalse(tap.unparsed)

    def test_a_json_body_with_one_line_over_max_line_and_no_content_type_is_measured(self):
        body = json.dumps({"model": "gpt-y", "pad": "x" * (usage_tap.MAX_LINE + 10),
                           "usage": {"input_tokens": 10, "output_tokens": 4}}).encode()
        tap, m = self.run_tap("openai", "", body, step=65536)
        self.assertEqual(m.buckets["output"], 4)
        self.assertFalse(tap.unparsed)

    def test_a_no_content_type_stream_over_max_body_is_measured_without_keeping_a_copy(self):
        tap = usage_tap.UsageTap("openai", "")
        delta = sse(("response.output_text.delta", {"type": "response.output_text.delta", "delta": "x" * 60000}))
        tap.feed(sse(("response.created", {"type": "response.created", "response": {"model": "gpt-x"}})))
        for _ in range(usage_tap.MAX_BODY // len(delta) + 2):
            tap.feed(delta)
        self.assertEqual(len(tap._raw), 0)
        tap.feed(openai_stream({"input_tokens": 3, "output_tokens": 2}))
        m = tap.result(True)
        self.assertEqual(m.buckets["output"], 2)
        self.assertFalse(tap.unparsed)

    def test_a_no_content_type_stream_with_a_line_over_max_line_is_unparsed(self):
        big = b"data: " + b"x" * (usage_tap.MAX_LINE + 10) + b"\n\n"
        tap = usage_tap.UsageTap("openai", "")
        for i in range(0, len(big), 65536):
            tap.feed(big[i:i + 65536])
        tap.feed(openai_stream({"input_tokens": 3, "output_tokens": 2}))
        m = tap.result(True)
        self.assertEqual(m.buckets["output"], 2)
        self.assertTrue(tap.unparsed)

    def test_a_no_content_type_non_stream_body_over_max_body_is_unparsed(self):
        tap = usage_tap.UsageTap("openai", "")
        for _ in range((usage_tap.MAX_BODY >> 20) + 2):
            tap.feed(b" " * (1 << 20))
        self.assertIsNone(tap.result(True))
        self.assertTrue(tap.unparsed)
        self.assertEqual(len(tap._raw), 0)

    def test_a_stated_content_type_is_never_overridden_by_the_body(self):
        tap, m = self.run_tap("openai", "application/json", openai_stream({"input_tokens": 1}))
        self.assertIsNone(m)
        self.assertTrue(tap.unparsed)

    def test_events_split_across_chunk_boundaries(self):
        data = anthropic_stream(cache_creation_input_tokens=400)
        _, whole = self.run_tap("anthropic", SSE, data)
        _, split = self.run_tap("anthropic", SSE, data, step=1)
        self.assertEqual(whole, split)
        crlf = data.replace(b"\n", b"\r\n")
        _, m = self.run_tap("anthropic", SSE, crlf, step=3)
        self.assertEqual(m, whole)

    def test_an_aborted_stream_yields_the_input_and_output_seen_with_complete_false(self):
        data = anthropic_stream()
        cut = data[:data.index(b"event: message_stop")]
        tap, m = self.run_tap("anthropic", SSE, cut, complete=False)
        self.assertFalse(m.complete)
        self.assertEqual(m.buckets["input"], 120)
        self.assertEqual(m.buckets["output"], 80)
        # cut before any message_delta: output comes from message_start
        head = data[:data.index(b"event: content_block_delta")]
        _, m = self.run_tap("anthropic", SSE, head, complete=False)
        self.assertEqual((m.buckets["input"], m.buckets["output"]), (120, 1))

    def test_anthropic_message_delta_usage_is_cumulative_and_taken_as_the_max(self):
        # server tools: message_delta repeats the whole usage, grown since message_start
        data = sse(
            ("message_start", {"type": "message_start", "message": {"model": "claude-x", "usage": {
                "input_tokens": 2000, "cache_read_input_tokens": 300, "output_tokens": 1,
                "cache_creation_input_tokens": 50,
                "cache_creation": {"ephemeral_5m_input_tokens": 40, "ephemeral_1h_input_tokens": 10}}}}),
            ("message_delta", {"type": "message_delta", "usage": {
                "input_tokens": 12000, "cache_read_input_tokens": 900, "output_tokens": 510,
                "cache_creation_input_tokens": 80,
                "cache_creation": {"ephemeral_5m_input_tokens": 60, "ephemeral_1h_input_tokens": 20}}}),
            ("message_stop", {"type": "message_stop"}))
        _, m = self.run_tap("anthropic", SSE, data)
        self.assertEqual(m.buckets, {"input": 12000, "output": 510, "cache_read": 900,
                                     "cache_write_5m": 60, "cache_write_1h": 20})

    def test_anthropic_message_delta_keeps_start_values_it_omits_or_lowers(self):
        data = sse(
            ("message_start", {"type": "message_start", "message": {"model": "claude-x", "usage": {
                "input_tokens": 2000, "cache_read_input_tokens": 300, "output_tokens": 1,
                "cache_creation": {"ephemeral_5m_input_tokens": 40, "ephemeral_1h_input_tokens": 10}}}}),
            ("message_delta", {"type": "message_delta", "usage": {"input_tokens": 12000, "output_tokens": 510}}),
            ("message_delta", {"type": "message_delta", "usage": {"input_tokens": 5, "output_tokens": 600}}))
        _, m = self.run_tap("anthropic", SSE, data)
        self.assertEqual(m.buckets, {"input": 12000, "output": 600, "cache_read": 300,
                                     "cache_write_5m": 40, "cache_write_1h": 10})

    def test_anthropic_delta_cache_write_total_without_breakdown_stays_disjoint(self):
        # start split 40 + 10; a delta giving only the total 80 grows the 5m part, not both
        data = sse(
            ("message_start", {"type": "message_start", "message": {"model": "claude-x", "usage": {
                "input_tokens": 1, "output_tokens": 1,
                "cache_creation": {"ephemeral_5m_input_tokens": 40, "ephemeral_1h_input_tokens": 10}}}}),
            ("message_delta", {"type": "message_delta", "usage": {"cache_creation_input_tokens": 80}}))
        _, m = self.run_tap("anthropic", SSE, data)
        self.assertEqual((m.buckets["cache_write_5m"], m.buckets["cache_write_1h"]), (70, 10))

    def test_anthropic_delta_split_after_a_start_total_does_not_double_count(self):
        # start carries the total only (150, held as 5m); the delta splits the same 150
        data = sse(
            ("message_start", {"type": "message_start", "message": {"model": "claude-x", "usage": {
                "input_tokens": 1, "output_tokens": 1, "cache_creation_input_tokens": 150}}}),
            ("message_delta", {"type": "message_delta", "usage": {
                "cache_creation": {"ephemeral_5m_input_tokens": 100, "ephemeral_1h_input_tokens": 50}}}))
        _, m = self.run_tap("anthropic", SSE, data)
        self.assertEqual((m.buckets["cache_write_5m"], m.buckets["cache_write_1h"]), (100, 50))

    def test_anthropic_delta_split_that_moves_tokens_keeps_the_total(self):
        data = sse(
            ("message_start", {"type": "message_start", "message": {"model": "claude-x", "usage": {
                "input_tokens": 1, "output_tokens": 1, "cache_creation_input_tokens": 150,
                "cache_creation": {"ephemeral_5m_input_tokens": 150, "ephemeral_1h_input_tokens": 0}}}}),
            ("message_delta", {"type": "message_delta", "usage": {
                "cache_creation_input_tokens": 150,
                "cache_creation": {"ephemeral_5m_input_tokens": 100, "ephemeral_1h_input_tokens": 50}}}))
        _, m = self.run_tap("anthropic", SSE, data)
        self.assertEqual((m.buckets["cache_write_5m"], m.buckets["cache_write_1h"]), (100, 50))

    def test_anthropic_delta_split_below_the_held_total_puts_the_remainder_in_5m(self):
        data = sse(
            ("message_start", {"type": "message_start", "message": {"model": "claude-x", "usage": {
                "input_tokens": 1, "output_tokens": 1, "cache_creation_input_tokens": 200}}}),
            ("message_delta", {"type": "message_delta", "usage": {
                "cache_creation": {"ephemeral_5m_input_tokens": 100, "ephemeral_1h_input_tokens": 50}}}))
        _, m = self.run_tap("anthropic", SSE, data)
        self.assertEqual((m.buckets["cache_write_5m"], m.buckets["cache_write_1h"]), (150, 50))

    def test_anthropic_split_never_exceeds_the_reported_total(self):
        data = sse(
            ("message_start", {"type": "message_start", "message": {"model": "claude-x", "usage": {
                "input_tokens": 1, "output_tokens": 1}}}),
            ("message_delta", {"type": "message_delta", "usage": {
                "cache_creation_input_tokens": 100,
                "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 120}}}))
        _, m = self.run_tap("anthropic", SSE, data)
        self.assertEqual((m.buckets["cache_write_5m"], m.buckets["cache_write_1h"]), (0, 100))

    def test_final_is_set_by_the_last_usage_event_only(self):
        tap = usage_tap.UsageTap("anthropic", SSE)
        data = anthropic_stream()
        tap.feed(data[:data.index(b"event: message_stop")])
        self.assertFalse(tap.final)
        tap.feed(data[data.index(b"event: message_stop"):])
        self.assertTrue(tap.final)
        for kind, final in (("response.created", False), ("response.completed", True),
                            ("response.incomplete", True), ("response.failed", True)):
            tap = usage_tap.UsageTap("openai", SSE)
            tap.feed(sse((kind, {"type": kind, "response": {"model": "m", "usage": None}})))
            self.assertEqual(tap.final, final, kind)

    def test_openai_failed_response_usage_is_counted(self):
        data = sse(
            ("response.created", {"type": "response.created", "response": {"model": "gpt-x", "usage": None}}),
            ("response.failed", {"type": "response.failed", "response": {"model": "gpt-x", "usage": {
                "input_tokens": 70, "output_tokens": 3}}}))
        _, m = self.run_tap("openai", SSE, data)
        self.assertEqual(m.buckets, {"input": 70, "cache_read": 0, "cache_write": 0, "output": 3})

    def test_an_openai_stream_cut_after_response_created_has_no_measurement_and_is_not_unparsed(self):
        data = sse(("response.created", {"type": "response.created", "response": {"model": "gpt-x", "usage": None}}),
                   ("response.output_text.delta", {"type": "response.output_text.delta", "delta": "hi"}))
        tap, m = self.run_tap("openai", SSE, data, complete=False)
        self.assertIsNone(m)
        self.assertFalse(tap.unparsed)

    def test_a_truncated_json_body_is_not_unparsed_but_a_complete_bad_one_is(self):
        body = json.dumps({"model": "gpt-y", "usage": {"input_tokens": 10, "output_tokens": 4}}).encode()
        for fmt in usage_tap.BUCKETS:
            tap, m = self.run_tap(fmt, "application/json", body[:-7], complete=False)
            self.assertIsNone(m)
            self.assertFalse(tap.unparsed, fmt)
            tap, m = self.run_tap(fmt, "application/json", body[:-7], complete=True)
            self.assertIsNone(m)
            self.assertTrue(tap.unparsed, fmt)

    def test_no_usage_gives_none(self):
        for fmt in usage_tap.BUCKETS:
            for ctype, data in ((SSE, b""), (SSE, sse(("ping", {"type": "ping"}))),
                                ("application/json", b""), ("application/json", b"{}")):
                _, m = self.run_tap(fmt, ctype, data)
                self.assertIsNone(m)

    def test_missing_model_is_unknown(self):
        body = json.dumps({"usage": {"input_tokens": 1, "output_tokens": 2}}).encode()
        _, m = self.run_tap("anthropic", "application/json", body)
        self.assertEqual(m.model, "unknown")
        data = sse(("response.completed", {"type": "response.completed",
                                           "response": {"usage": {"input_tokens": 1, "output_tokens": 2}}}))
        _, m = self.run_tap("openai", SSE, data)
        self.assertEqual(m.model, "unknown")

    def test_garbage_lines_are_ignored_and_never_raise(self):
        good = anthropic_stream()
        junk = (b"\xff\xfe\n: comment\ndata: {not json\ndata: [DONE]\ndata: 5\ndata: [1]\n"
                b"event\n\n" b'data: {"type": "message_start", "message": 7}\n\n'
                b'data: {"type": "message_delta", "usage": {"output_tokens": true}}\n\n')
        tap, m = self.run_tap("anthropic", SSE, junk + good)
        self.assertEqual(m.buckets["output"], 80)
        for fmt in usage_tap.BUCKETS:
            for ctype in (SSE, "application/json"):
                t = usage_tap.UsageTap(fmt, ctype)
                t.feed(b"\x00\xff[[[")
                t.feed(b'{"usage": 3}')
                t.feed(None)  # type: ignore[arg-type]
                t.result(True)

    def test_a_line_over_max_line_sets_unparsed_and_drops_it(self):
        big = b"data: " + b"x" * (usage_tap.MAX_LINE + 10) + b"\n\n"
        tap = usage_tap.UsageTap("anthropic", SSE)
        for i in range(0, len(big), 65536):
            tap.feed(big[i:i + 65536])
        self.assertTrue(tap.unparsed)
        tap.feed(anthropic_stream())
        m = tap.result(True)
        self.assertEqual(m.buckets["output"], 80)
        self.assertLess(len(tap._buf), usage_tap.MAX_LINE + 1)

    def test_a_json_body_over_max_body_sets_unparsed(self):
        tap = usage_tap.UsageTap("openai", "application/json")
        chunk = b" " * (1 << 20)
        for _ in range((usage_tap.MAX_BODY >> 20) + 2):
            tap.feed(chunk)
        self.assertTrue(tap.unparsed)
        self.assertLessEqual(len(tap._buf), usage_tap.MAX_BODY)
        tap.feed(b'{"usage": {"input_tokens": 1}}')
        self.assertIsNone(tap.result(True))

    def test_the_two_bucket_sets_are_disjoint_by_construction(self):
        self.assertEqual(usage_tap.BUCKETS["anthropic"],
                         ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h"))
        self.assertEqual(usage_tap.BUCKETS["openai"],
                         ("input", "cache_read", "cache_write", "output"))
        # Anthropic reports input as uncached already: it is taken as is
        data = anthropic_stream(input_tokens=7, cache_read_input_tokens=100)
        _, m = self.run_tap("anthropic", SSE, data)
        self.assertEqual((m.buckets["input"], m.buckets["cache_read"]), (7, 100))
        # OpenAI input includes the cached tokens: input + cache_read + cache_write == input_tokens
        data = openai_stream({"input_tokens": 500, "input_tokens_details": {"cached_tokens": 200},
                              "cache_write_input_tokens": 50, "output_tokens": 9})
        _, m = self.run_tap("openai", SSE, data)
        self.assertEqual(m.buckets["input"] + m.buckets["cache_read"] + m.buckets["cache_write"], 500)


def _measure(fmt, body, content_type="application/json"):
    tap = usage_tap.UsageTap(fmt, content_type)
    tap.feed(body)
    return tap.result(True)


class CostTests(unittest.TestCase):
    def test_openrouter_messages_json_cost(self):
        body = json.dumps({"model": "m", "usage": {
            "input_tokens": 18, "output_tokens": 4, "cost": 3.8e-06,
            "cost_details": {"upstream_inference_cost": 3.8e-06}}}).encode()
        m = _measure("anthropic", body)
        self.assertEqual(m.cost, 3.8e-06)
        self.assertEqual(m.buckets["input"], 18)
        self.assertNotIn("cost", m.buckets)

    def test_hub_messages_stream_cost_in_message_delta_survives_message_stop(self):
        body = sse(
            ("message_start", {"type": "message_start", "message": {
                "model": "m", "usage": {"input_tokens": 18, "output_tokens": 1}}}),
            ("message_delta", {"type": "message_delta", "usage": {
                "input_tokens": 18, "output_tokens": 4, "cost": 2.622e-06}}),
            ("message_stop", {"type": "message_stop", "usage": {"input_tokens": 18, "output_tokens": 4}}),
        )
        m = _measure("anthropic", body, SSE)
        self.assertEqual(m.cost, 2.622e-06)
        self.assertEqual(m.buckets["output"], 4)

    def test_cost_only_message_delta(self):
        body = sse(
            ("message_start", {"type": "message_start", "message": {
                "model": "m", "usage": {"input_tokens": 18, "output_tokens": 1}}}),
            ("message_delta", {"type": "message_delta", "usage": {"cost": 7e-06}}),
        )
        self.assertEqual(_measure("anthropic", body, SSE).cost, 7e-06)

    def test_openai_responses_stream_cost(self):
        body = sse(
            ("response.created", {"type": "response.created", "response": {"model": "m", "usage": None}}),
            ("response.completed", {"type": "response.completed", "response": {"model": "m", "usage": {
                "input_tokens": 10, "output_tokens": 5, "cost": 5.5784e-05}}}),
        )
        self.assertEqual(_measure("openai", body, SSE).cost, 5.5784e-05)
        null = sse(
            ("response.completed", {"type": "response.completed", "response": {"model": "m", "usage": {
                "input_tokens": 10, "output_tokens": 5, "cost": None}}}),
        )
        m = _measure("openai", null, SSE)
        self.assertIsNone(m.cost)
        self.assertEqual(m.buckets["output"], 5)
        m = _measure("openai", json.dumps({"model": "m", "usage": {
            "input_tokens": 1, "output_tokens": 1, "cost": None}}).encode())
        self.assertIsNone(m.cost)

    def test_openai_chat_chunk_cost(self):
        body = json.dumps({"model": "m", "usage": {
            "prompt_tokens": 9, "completion_tokens": 3, "cost": 1.25e-05}}).encode()
        m = _measure("openai", body)
        self.assertEqual(m.cost, 1.25e-05)
        self.assertEqual(m.buckets["input"], 9)

    def test_cost_is_cumulative_max(self):
        deltas = [("message_delta", {"type": "message_delta", "usage": {"output_tokens": 1, "cost": c}})
                  for c in (1e-5, 3e-5, 2e-5)]
        self.assertEqual(_measure("anthropic", sse(*deltas), SSE).cost, 3e-05)

    def test_invalid_costs_are_none(self):
        for bad in ["1.5", True, -1.0, float("nan"), float("inf"), 1e4 + 1, [], {}]:
            with self.subTest(cost=bad):
                body = json.dumps({"model": "m", "usage": {
                    "input_tokens": 18, "output_tokens": 4, "cost": bad}}).encode()
                m = _measure("anthropic", body)
                self.assertIsNone(m.cost)
                self.assertEqual(m.buckets["input"], 18)

    def test_no_cost_field_is_none(self):
        body = json.dumps({"model": "m", "usage": {"input_tokens": 18, "output_tokens": 4}}).encode()
        self.assertIsNone(_measure("anthropic", body).cost)


if __name__ == "__main__":
    unittest.main()
