#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""credproxy counts the tokens of the generation responses it relays, for a route that carries a
`usage` object, without changing a byte of what it relays. The upstream is a fake on loopback (the
harness of tests/test_credproxy.py); the counters live in a temp directory.
"""
import gzip
import json
import os
import re
import signal
import socket
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from tests.helpers import json_reply
from tests.test_credproxy import Base, credproxy

MODEL = "model-alpha"


def ev(name, obj):
    return b"event: %s\ndata: %s\n\n" % (name.encode(), json.dumps(obj).encode())


def anthropic_events(model=MODEL, inp=120, out=80):
    return [
        ev("message_start", {"type": "message_start", "message": {
            "model": model, "usage": {
                "input_tokens": inp, "cache_read_input_tokens": 4000, "cache_creation_input_tokens": 400,
                "cache_creation": {"ephemeral_5m_input_tokens": 300, "ephemeral_1h_input_tokens": 100},
                "output_tokens": 1}}}),
        ev("content_block_delta", {"type": "content_block_delta", "index": 0,
                                   "delta": {"type": "text_delta", "text": "hello"}}),
        ev("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                             "usage": {"output_tokens": out}}),
        ev("message_stop", {"type": "message_stop"}),
    ]


def chunked(h, parts, headers=(), end=True):
    """Answer 200 with PARTS as HTTP chunks; END false leaves the stream unterminated (an abort)."""
    h.send_response(200)
    h.send_header("content-type", "text/event-stream")
    for k, v in headers:
        h.send_header(k, v)
    h.send_header("transfer-encoding", "chunked")
    h.end_headers()
    try:
        for p in parts:
            if callable(p):
                p()
                continue
            h.wfile.write(b"%x\r\n%s\r\n" % (len(p), p))
            h.wfile.flush()
        if end:
            h.wfile.write(b"0\r\n\r\n")
    except OSError:
        pass
    h.close_connection = True


ANTHROPIC_BUCKETS = {"input": 120, "output": 80, "cache_read": 4000, "cache_write_5m": 300, "cache_write_1h": 100}


class UsageBase(Base):
    def setUp(self):
        super().setUp()
        self.cdir = self.dir / "counters"
        self.cdir.mkdir()
        self.up.respond = lambda h: chunked(h, anthropic_events())

    def usage_route(self, fmt="anthropic", path="/v1/messages", require=False, **kw):
        return self.route(usage={"format": fmt, "path": path, "require_counters": require}, **kw)

    def start_usage(self, *routes, **kw):
        kw.setdefault("counters_dir", str(self.cdir))
        return self.start(*(routes or (self.usage_route(),)), **kw)

    def counts(self):
        m = next(s.metering for s in self.servers if s.metering is not None)
        return m.counters.snapshot()

    def wait_for(self, cond, timeout=5):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if cond():
                return True
            time.sleep(0.02)
        return cond()

    def raw(self, port, method="POST", path="/v1/messages", body=b"{}", headers=()):
        """The exact bytes the client receives, Date lines removed (they carry the clock)."""
        s = socket.create_connection(("127.0.0.1", port), timeout=10)
        head = "%s %s HTTP/1.1\r\nHost: x\r\ncontent-length: %d\r\n" % (method, path, len(body))
        head += "".join("%s: %s\r\n" % kv for kv in headers)
        s.sendall(head.encode() + b"\r\n" + body)
        out = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            out += chunk
        s.close()
        return re.sub(rb"(?im)^date:[^\r\n]*\r\n", b"", out)


class Counting(UsageBase):
    def test_a_counted_stream_adds_the_models_buckets(self):
        (port,) = self.start_usage()
        status, headers, body = self.request(port)
        self.assertEqual(status, 200)
        self.assertIn(b"message_stop", body)
        self.request(port, path="/v1/messages?beta=true")  # the query is ignored
        c = self.counts()
        self.assertEqual(c["models"], {MODEL: {k: 2 * v for k, v in ANTHROPIC_BUCKETS.items()}})
        self.assertEqual((c["incomplete"], c["unparsed"]), (0, 0))

    def test_an_openai_json_body_is_counted(self):
        self.up.respond = lambda h: json_reply(h, 200, {"model": "model-beta", "usage": {
            "input_tokens": 1000, "input_tokens_details": {"cached_tokens": 600}, "output_tokens": 50}})
        (port,) = self.start_usage(self.usage_route(fmt="openai", path="/v1/responses"))
        self.assertEqual(self.request(port, path="/v1/responses")[0], 200)
        self.assertEqual(self.counts()["models"],
                         {"model-beta": {"input": 400, "cache_read": 600, "cache_write": 0, "output": 50}})

    def test_an_openai_stream_with_no_content_type_is_counted(self):
        """The Codex ChatGPT-login backend sends its stream with no Content-Type header."""
        usage = {"input_tokens": 18, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 5}
        events = [ev("response.created", {"type": "response.created", "response": {"model": "gpt-x"}}),
                  ev("response.completed", {"type": "response.completed",
                                            "response": {"model": "gpt-x", "usage": usage}})]

        def respond(h):
            h.send_response(200)
            h.send_header("transfer-encoding", "chunked")
            h.end_headers()
            for p in events:
                h.wfile.write(b"%x\r\n%s\r\n" % (len(p), p))
                h.wfile.flush()
            h.wfile.write(b"0\r\n\r\n")
            h.close_connection = True

        self.up.respond = respond
        (port,) = self.start_usage(self.usage_route(fmt="openai", path="/v1/responses"))
        status, headers, body = self.request(port, path="/v1/responses")
        self.assertEqual(status, 200)
        self.assertNotIn("content-type", {k.lower() for k in headers})
        self.assertIn(b"response.completed", body)
        c = self.counts()
        self.assertEqual(c["models"], {"gpt-x": {"input": 18, "cache_read": 0, "cache_write": 0, "output": 5}})
        self.assertEqual((c["incomplete"], c["unparsed"]), (0, 0))

    def test_count_tokens_is_not_counted(self):
        self.up.respond = lambda h: json_reply(h, 200, {"input_tokens": 1234})
        (port,) = self.start_usage()
        self.assertEqual(self.request(port, path="/v1/messages/count_tokens")[0], 200)
        c = self.counts()
        self.assertEqual((c["models"], c["unparsed"], c["incomplete"]), ({}, 0, 0))

    def test_other_paths_methods_and_non_2xx_are_not_counted(self):
        (port,) = self.start_usage()
        self.request(port, method="GET", path="/v1/messages", body=None)
        self.request(port, method="PUT", path="/v1/messages")
        self.request(port, path="/v1/models")
        self.request(port, path="/v1/messages/")
        self.up.respond = lambda h: json_reply(h, 400, {"model": MODEL, "usage": {"input_tokens": 9}})
        self.assertEqual(self.request(port)[0], 400)
        self.up.respond = lambda h: json_reply(h, 529, {"type": "error"})
        self.assertEqual(self.request(port)[0], 529)
        c = self.counts()
        self.assertEqual((c["models"], c["unparsed"], c["incomplete"]), ({}, 0, 0))
        self.assertEqual(len(self.up.requests), 6)

    def test_concurrent_requests_sum_exactly(self):
        self.up.respond = lambda h: chunked(h, anthropic_events(inp=10, out=3))
        (port,) = self.start_usage()
        with ThreadPoolExecutor(16) as pool:
            statuses = list(pool.map(lambda _: self.request(port)[0], range(80)))
        self.assertEqual(statuses, [200] * 80)
        self.assertTrue(self.wait_for(lambda: self.counts()["models"].get(MODEL, {}).get("input") == 800))
        b = self.counts()["models"][MODEL]
        self.assertEqual((b["input"], b["output"], b["cache_read"]), (800, 240, 320000))


class RelayIdentity(UsageBase):
    def both(self):
        """Two routes to the same upstream: one plain, one counting."""
        return self.start_usage(self.route(name="plain"), self.usage_route(name="counted"))

    def test_the_relayed_bytes_are_identical_with_the_tap_on(self):
        parts = anthropic_events()
        whole = b"".join(parts)
        split = [whole[i:i + 7] for i in range(0, len(whole), 7)]  # events cut across chunk boundaries
        self.up.respond = lambda h: chunked(h, split, headers=[("x-request-id", "req-1")])
        plain, counted = self.both()
        a = self.raw(plain)
        b = self.raw(counted)
        self.assertIn(b"message_stop", a)
        self.assertEqual(a, b)
        self.assertEqual(self.counts()["models"][MODEL], ANTHROPIC_BUCKETS)

    def test_a_tap_that_raises_does_not_change_the_relay(self):
        plain, counted = self.both()
        expected = self.raw(plain)
        with mock.patch.object(credproxy.usage_tap.UsageTap, "feed", side_effect=RuntimeError("boom")):
            got = self.raw(counted)
        self.assertEqual(got, expected)
        with mock.patch.object(credproxy.usage_tap.UsageTap, "result", side_effect=RuntimeError("boom")):
            self.assertEqual(self.raw(counted), expected)
        with mock.patch.object(credproxy.usage_tap, "UsageTap", side_effect=RuntimeError("boom")):
            self.assertEqual(self.raw(counted), expected)
        with mock.patch.object(credproxy.counters.Counters, "add", side_effect=RuntimeError("boom")):
            self.assertEqual(self.raw(counted), expected)
        self.assertNotIn("Traceback", self.log.getvalue())
        self.assertEqual(self.log.getvalue().count("credproxy counted POST /v1/messages -> 200"), 4)

    def test_a_gzip_response_is_inflated_for_the_tap_and_relayed_unchanged(self):
        packed = gzip.compress(b"".join(anthropic_events()))
        parts = [packed[i:i + 50] for i in range(0, len(packed), 50)]
        self.up.respond = lambda h: chunked(h, parts, headers=[("content-encoding", "gzip")])
        plain, counted = self.both()
        a = self.raw(plain, headers=[("accept-encoding", "gzip")])
        b = self.raw(counted, headers=[("accept-encoding", "gzip")])
        self.assertEqual(a, b)
        self.assertIn(b"".join(parts[:2]), b.replace(b"\r\n", b""))  # still the compressed bytes
        self.assertEqual(self.counts()["models"][MODEL], ANTHROPIC_BUCKETS)

    def test_another_content_encoding_is_unparsed(self):
        blob = b"\x1b\x00\x00not-really-brotli"
        self.up.respond = lambda h: chunked(h, [blob], headers=[("content-encoding", "br")])
        plain, counted = self.both()
        self.assertEqual(self.raw(plain), self.raw(counted))
        c = self.counts()
        self.assertEqual((c["models"], c["unparsed"]), ({}, 1))


class AcceptEncoding(UsageBase):
    def test_accept_encoding_identity_is_sent_upstream_for_counted_requests(self):
        (port,) = self.start_usage()
        self.request(port, headers={"Accept-Encoding": "gzip, br"})
        self.raw(port, headers=[("ACCEPT-ENCODING", "gzip, br"), ("accept-encoding", "deflate")])
        for req in self.up.requests:
            self.assertEqual(req["headers"]["accept-encoding"], "identity")
            self.assertNotIn("gzip", json.dumps(req["headers"]))

    def test_other_requests_keep_the_clients_accept_encoding(self):
        plain = self.start_usage(self.route(name="plain"), self.usage_route(name="counted"))
        self.request(plain[1], path="/v1/messages/count_tokens", headers={"Accept-Encoding": "gzip, br"})
        self.request(plain[0], headers={"Accept-Encoding": "gzip, br"})
        self.assertEqual([r["headers"]["accept-encoding"] for r in self.up.requests], ["gzip, br", "gzip, br"])


class Interrupted(UsageBase):
    def test_an_aborted_upstream_counts_what_was_seen_and_marks_incomplete(self):
        self.up.respond = lambda h: chunked(h, anthropic_events()[:2], end=False)
        (port,) = self.start_usage()
        self.raw(port)
        c = self.counts()
        self.assertEqual(c["models"][MODEL], {**ANTHROPIC_BUCKETS, "output": 1})
        self.assertEqual(c["incomplete"], 1)

    def test_a_client_that_hangs_up_mid_stream_still_counts_and_does_not_raise(self):
        gate = threading.Event()
        pad = b": " + b"x" * 4000 + b"\n\n"
        events = anthropic_events()
        self.up.respond = lambda h: chunked(h, [events[0], lambda: gate.wait(10)] + [pad] * 400 + events[2:])
        (port,) = self.start_usage()
        s = socket.create_connection(("127.0.0.1", port), timeout=10)
        s.sendall(b"POST /v1/messages HTTP/1.1\r\nHost: x\r\ncontent-length: 2\r\n\r\n{}")
        got = b""
        while b"message_start" not in got:
            got += s.recv(65536)
        s.close()
        gate.set()
        self.assertTrue(self.wait_for(lambda: "-> 200" in self.log.getvalue()))
        c = self.counts()
        self.assertEqual(c["models"][MODEL]["input"], 120)
        self.assertEqual(c["incomplete"], 1)
        self.assertNotIn("Traceback", self.log.getvalue())

    def hang_up_after(self, marker, parts, fmt="anthropic", path="/v1/messages"):
        """Relay PARTS (a gate waits after MARKER's part), the client hanging up once it has seen
        MARKER; returns the counts once the proxy has logged the response."""
        gate = threading.Event()
        pad = b": " + b"x" * 4000 + b"\n\n"
        cut = next(i for i, p in enumerate(parts) if marker in p) + 1
        self.up.respond = lambda h: chunked(h, parts[:cut] + [lambda: gate.wait(10)] + [pad] * 400
                                            + parts[cut:])
        (port,) = self.start_usage(self.usage_route(fmt=fmt, path=path))
        s = socket.create_connection(("127.0.0.1", port), timeout=10)
        s.sendall(b"POST %s HTTP/1.1\r\nHost: x\r\ncontent-length: 2\r\n\r\n{}" % path.encode())
        got = b""
        while marker not in got:
            got += s.recv(65536)
        s.close()
        gate.set()
        self.assertTrue(self.wait_for(lambda: "-> 200" in self.log.getvalue()))
        return self.counts()

    def test_a_client_hang_up_after_message_stop_is_complete(self):
        c = self.hang_up_after(b"message_stop", anthropic_events())
        self.assertEqual((c["models"][MODEL], c["incomplete"], c["unparsed"]), (ANTHROPIC_BUCKETS, 0, 0))

    def test_a_client_hang_up_after_response_completed_is_complete(self):
        done = ev("response.completed", {"type": "response.completed", "response": {
            "model": "model-beta", "usage": {"input_tokens": 9, "output_tokens": 2}}})
        c = self.hang_up_after(b"response.completed", [done], fmt="openai", path="/v1/responses")
        self.assertEqual((c["models"]["model-beta"]["input"], c["incomplete"]), (9, 0))

    def test_a_client_hang_up_before_any_usage_is_incomplete(self):
        c = self.hang_up_after(b"ping", [b": ping\n\n"] + anthropic_events())
        self.assertEqual((c["models"], c["incomplete"], c["unparsed"]), ({}, 1, 0))

    def test_an_openai_stream_cut_after_response_created_is_incomplete(self):
        created = ev("response.created", {"type": "response.created",
                                          "response": {"model": "model-beta", "usage": None}})
        delta = ev("response.output_text.delta", {"type": "response.output_text.delta", "delta": "hi"})
        self.up.respond = lambda h: chunked(h, [created, delta], end=False)
        (port,) = self.start_usage(self.usage_route(fmt="openai", path="/v1/responses"))
        self.raw(port, path="/v1/responses")
        c = self.counts()
        self.assertEqual((c["models"], c["incomplete"], c["unparsed"]), ({}, 1, 0))

    def test_an_anthropic_stream_cut_before_message_start_is_incomplete(self):
        self.up.respond = lambda h: chunked(h, [b": ping\n\n"], end=False)
        (port,) = self.start_usage()
        self.raw(port)
        c = self.counts()
        self.assertEqual((c["models"], c["incomplete"], c["unparsed"]), ({}, 1, 0))

    def test_a_json_body_cut_short_is_incomplete_not_unparsed(self):
        body = json.dumps({"model": "model-beta", "usage": {"input_tokens": 9, "output_tokens": 1}}).encode()

        def short(h):
            h.send_response(200)
            h.send_header("content-type", "application/json")
            h.send_header("content-length", str(len(body)))
            h.end_headers()
            h.wfile.write(body[:-6])
            h.close_connection = True
        self.up.respond = short
        (port,) = self.start_usage(self.usage_route(fmt="openai", path="/v1/responses"))
        self.raw(port, path="/v1/responses")
        c = self.counts()
        self.assertEqual((c["models"], c["incomplete"], c["unparsed"]), ({}, 1, 0))

    def test_a_complete_response_without_usage_is_neither(self):
        self.up.respond = lambda h: chunked(h, [b": ping\n\n"])
        (port,) = self.start_usage()
        self.raw(port)
        c = self.counts()
        self.assertEqual((c["models"], c["incomplete"], c["unparsed"]), ({}, 0, 0))


class Logging(UsageBase):
    def test_unparsed_is_logged_at_most_once_a_minute(self):
        self.up.respond = lambda h: chunked(h, [b"zzz"], headers=[("content-encoding", "br")])
        (port,) = self.start_usage()
        for _ in range(3):
            self.raw(port)
        line = "credproxy claude: a response could not be measured"
        self.assertEqual(self.log.getvalue().count(line), 1)
        self.assertEqual(self.counts()["unparsed"], 3)
        self.servers[0].metering.unparsed_logged_at -= 61
        self.raw(port)
        self.assertEqual(self.log.getvalue().count(line), 2)

    def test_the_tap_never_logs_content(self):
        (port,) = self.start_usage()
        self.request(port)
        self.assertNotIn("hello", self.log.getvalue())
        self.assertNotIn(MODEL, self.log.getvalue())


@unittest.skipIf(os.geteuid() == 0, "root writes any directory")
class UnwritableChmod(UsageBase):
    def test_a_read_only_directory_is_unwritable(self):
        os.chmod(self.cdir, 0o500)
        self.addCleanup(os.chmod, self.cdir, 0o700)
        with self.assertRaises(credproxy.RouteError):
            self.start_usage(self.usage_route(require=True))


class Unwritable(UsageBase):
    def test_require_counters_with_an_unwritable_directory_stops_serve_with_a_route_error(self):
        ready = self.dir / "ready"
        missing = str(self.dir / "missing")
        with self.assertRaises(credproxy.RouteError) as cm:
            self.start_usage(self.usage_route(require=True), ready=str(ready), counters_dir=missing)
        self.assertIn("counters", str(cm.exception))
        self.assertFalse(ready.exists())
        routes = self.dir / "routes.json"
        routes.write_text(json.dumps({"routes": [self.usage_route(require=True)]}))
        with mock.patch.dict(os.environ, {"CREDPROXY_COUNTERS_DIR": missing}), \
                mock.patch.object(credproxy.signal, "signal"):
            with self.assertRaises(SystemExit) as cm:
                credproxy.main(["credproxy.py", str(routes)])
        self.assertIn("counters", str(cm.exception.code))

    def test_without_require_counters_an_unwritable_directory_only_logs_and_serves(self):
        ready = self.dir / "ready"
        (port,) = self.start_usage(ready=str(ready), counters_dir=str(self.dir / "missing"))
        self.assertTrue(ready.exists())
        self.assertIn("credproxy: counters not writable, not counting", self.log.getvalue())
        self.assertIsNone(self.servers[0].metering)
        status, _, body = self.request(port, headers={"Accept-Encoding": "gzip"})
        self.assertEqual(status, 200)
        self.assertIn(b"message_stop", body)
        self.assertEqual(self.up.requests[0]["headers"]["accept-encoding"], "gzip")  # not counting: untouched


class Shutdown(UsageBase):
    def test_sigterm_flushes(self):
        (port,) = self.start_usage()
        self.request(port)
        handler = credproxy.sigterm_handler(self.servers)
        with mock.patch.object(credproxy.os, "_exit") as ex:
            handler(signal.SIGTERM, None)
        ex.assert_called_once_with(0)
        data = json.loads((self.cdir / "counts.json").read_text())
        self.assertEqual(data["models"][MODEL], ANTHROPIC_BUCKETS)
        with mock.patch.object(credproxy.counters.Counters, "stop", side_effect=RuntimeError("x")), \
                mock.patch.object(credproxy.os, "_exit") as ex:
            handler(signal.SIGTERM, None)
        ex.assert_called_once_with(0)

    def test_stop_ends_the_counters_flusher_after_a_last_write(self):
        (port,) = self.start_usage()
        self.request(port)
        store = self.servers[0].metering.counters
        flusher = store._thread
        self.assertTrue(flusher.is_alive())
        for s in self.servers:
            credproxy.stop(s)
        self.assertFalse(flusher.is_alive())
        data = json.loads((self.cdir / "counts.json").read_text())
        self.assertEqual(data["models"][MODEL], ANTHROPIC_BUCKETS)

    def test_sigterm_ends_the_flusher(self):
        self.start_usage()
        flusher = self.servers[0].metering.counters._thread
        with mock.patch.object(credproxy.os, "_exit"):
            credproxy.sigterm_handler(self.servers)(signal.SIGTERM, None)
        self.assertFalse(flusher.is_alive())

    def sigterm_during_a_slow_response(self, upstream_wait, drain_wait):
        """SIGTERM while a counted response is in flight (the upstream pauses UPSTREAM_WAIT seconds
        after message_start); the handler waits up to DRAIN_WAIT. The counts.json written."""
        gate = threading.Event()
        events = anthropic_events()
        self.up.respond = lambda h: chunked(h, [events[0], lambda: gate.wait(upstream_wait)] + events[1:])
        self.addCleanup(gate.set)
        (port,) = self.start_usage()
        metering = self.servers[0].metering
        client = threading.Thread(target=self.raw, args=(port,), daemon=True)
        client.start()
        self.assertTrue(self.wait_for(lambda: metering.in_flight() == 1))
        with mock.patch.object(credproxy, "DRAIN_WAIT", drain_wait), \
                mock.patch.object(credproxy.os, "_exit") as ex:
            started = time.monotonic()
            credproxy.sigterm_handler(self.servers)(signal.SIGTERM, None)
            took = time.monotonic() - started
        ex.assert_called_once_with(0)
        self.assertLess(took, drain_wait + 1.0)
        return json.loads((self.cdir / "counts.json").read_text()), gate, client

    def test_sigterm_waits_for_a_counted_response_that_finishes_in_time(self):
        data, _, _ = self.sigterm_during_a_slow_response(0.3, 3.0)
        self.assertEqual((data["models"][MODEL], data["incomplete"]), (ANTHROPIC_BUCKETS, 0))

    def test_a_counted_response_that_outlives_the_sigterm_wait_adds_incomplete(self):
        data, gate, client = self.sigterm_during_a_slow_response(10, 0.3)
        self.assertEqual((data["models"], data["incomplete"]), ({}, 1))
        gate.set()  # finishing after the wait counts nothing more
        client.join(5)
        self.assertTrue(self.wait_for(lambda: self.servers[0].metering.in_flight() == 0))
        self.assertEqual(self.counts()["incomplete"], 1)
        self.assertEqual(self.counts()["models"], {})

    def test_sigterm_without_counting_only_exits(self):
        self.start(self.route())
        with mock.patch.object(credproxy.os, "_exit") as ex:
            credproxy.sigterm_handler(self.servers)(signal.SIGTERM, None)
        ex.assert_called_once_with(0)


def costed_events(cost=2.622e-06, stop=True):
    evs = anthropic_events()
    evs[2] = ev("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                                  "usage": {"output_tokens": 80, "cost": cost}})
    return evs if stop else evs[:2]


class ReportedCost(UsageBase):
    def route_with(self, report_cost):
        u = {"format": "anthropic", "path": "/v1/messages", "require_counters": False}
        if report_cost is not None:
            u["report_cost"] = report_cost
        return self.route(usage=u)

    def test_a_report_cost_route_records_the_cost(self):
        self.up.respond = lambda h: chunked(h, costed_events())
        (port,) = self.start_usage(self.route_with(True))
        self.request(port)
        b = self.counts()["models"][MODEL]
        self.assertEqual((b["responses"], b["cost_n"], b["cost_nusd"]), (1, 1, 2622))

    def test_a_route_without_report_cost_records_none(self):
        self.up.respond = lambda h: chunked(h, costed_events())
        (port,) = self.start_usage(self.route_with(None))
        self.request(port)
        b = self.counts()["models"][MODEL]
        for k in ("responses", "cost_n", "cost_nusd"):
            self.assertNotIn(k, b)

    def test_a_stream_cut_before_message_delta_has_no_cost(self):
        self.up.respond = lambda h: chunked(h, costed_events(stop=False), end=False)
        (port,) = self.start_usage(self.route_with(True))
        self.raw(port)
        c = self.counts()
        self.assertEqual(c["incomplete"], 1)
        self.assertNotIn("cost_n", c["models"][MODEL])


class Validation(UsageBase):
    def test_check_route_rejects_a_bad_usage_object(self):
        good = {"format": "anthropic", "path": "/v1/messages", "require_counters": False}
        credproxy.check_route(self.route(usage=good))
        credproxy.check_route(self.route(usage={**good, "format": "openai", "path": "/backend-api/codex/responses"}))
        credproxy.check_route(self.route(usage={**good, "report_cost": True}))
        credproxy.check_route(self.route(usage={**good, "report_cost": False}))
        for bad in ({**good, "report_cost": "yes"}, {**good, "report_cost": 1}, {**good, "extra": 1}, {"format": "anthropic", "path": "/v1/messages"},
                    {**good, "format": "gemini"}, {**good, "path": "v1/messages"}, {**good, "path": "/v1/"},
                    {**good, "path": "/v1/../x"}, {**good, "path": "/v1/messages?x=1"}, {**good, "path": 5},
                    {**good, "require_counters": 1}, {**good, "require_counters": "yes"},
                    "anthropic", None):
            with self.assertRaises(credproxy.RouteError, msg=repr(bad)):
                credproxy.check_route(self.route(usage=bad))


if __name__ == "__main__":
    unittest.main()
