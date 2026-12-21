#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""harness/images/proxy/credproxy.py against a fake upstream on loopback: the proxy holds the
credential, the agent holds a placeholder. The proxy's `open_connection` (TLS through tinyproxy)
is replaced by one that reaches the fakes over plain http on loopback, by host name.
"""
import http.client
import io
import json
import re
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

from tests.helpers import Upstream, load_script

REPO = Path(__file__).resolve().parent.parent
credproxy = load_script(REPO / "harness/images/proxy/credproxy.py", "credproxy")

SECRET = "sk-REAL-0123456789abcdef"


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.secret = self.dir / "secret"
        self.secret.write_text(SECRET + "\n")
        self.up = Upstream()
        self.addCleanup(self.up.close)
        self.log = io.StringIO()
        patch = mock.patch("sys.stderr", self.log)  # handler threads log to the global stderr
        patch.start()
        self.addCleanup(patch.stop)
        self.hosts = {"api.anthropic.com": self.up.port}  # host name -> the fake that stands in for it
        connect = mock.patch.object(credproxy, "open_connection", self.connect)
        connect.start()
        self.addCleanup(connect.stop)
        self.servers = []

    def connect(self, host, port, connect_timeout=15, read_timeout=600):
        if host not in self.hosts:
            raise OSError("no route to host")
        conn = http.client.HTTPConnection("127.0.0.1", self.hosts[host], timeout=connect_timeout)
        conn.connect()
        conn.sock.settimeout(read_timeout)
        return conn

    def route(self, **kw):
        r = {"name": "claude", "listen": 0, "upstream_host": "api.anthropic.com",
             "upstream_prefix": "", "path_allow": "/v1/", "auth": {"header": "x-api-key"},
             "secret_file": str(self.secret)}
        r.update(kw)
        return r

    def start(self, *routes, **kw):
        servers = credproxy.serve(list(routes), **kw)
        self.servers += servers
        self.addCleanup(lambda: [credproxy.stop(s) for s in servers])
        return [s.server_address[1] for s in servers]

    def logged(self, text, timeout=5):
        """The log once it holds `text`: a request's line is written after its response is sent."""
        deadline = time.monotonic() + timeout
        while text not in self.log.getvalue() and time.monotonic() < deadline:
            time.sleep(0.01)
        return self.log.getvalue()

    def request(self, port, method="POST", path="/v1/messages", body=b'{"a":1}', headers=None, raw=False):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        h = dict(headers or {})
        c.request(method, path, body, h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, dict((k.lower(), v) for k, v in r.getheaders()), data


class Injection(Base):
    def test_x_api_key_is_injected_and_the_agents_own_credentials_are_stripped(self):
        (port,) = self.start(self.route())
        status, _, body = self.request(port, headers={
            "x-api-key": "PLACEHOLDER-KEY-0123456789", "authorization": "Bearer PLACEHOLDER",
            "api-key": "p", "cookie": "a=b", "proxy-authorization": "x", "chatgpt-account-id": "acct",
            "anthropic-version": "2023-06-01", "content-type": "application/json"})
        self.assertEqual((status, json.loads(body)), (200, {"ok": True}))
        (req,) = self.up.requests
        h = req["headers"]
        self.assertEqual(h["x-api-key"], SECRET)
        for gone in ("authorization", "api-key", "cookie", "proxy-authorization", "chatgpt-account-id"):
            self.assertNotIn(gone, h)
        self.assertEqual(h["anthropic-version"], "2023-06-01")
        self.assertEqual(req["body"], b'{"a":1}')
        self.assertEqual(h["host"], "api.anthropic.com")

    def test_bearer_strategy(self):
        (port,) = self.start(self.route(auth={"header": "authorization", "scheme": "Bearer"}))
        self.request(port, headers={"x-api-key": "PLACEHOLDER", "anthropic-beta": "oauth-2025-04-20"})
        h = self.up.requests[0]["headers"]
        self.assertEqual(h["authorization"], "Bearer " + SECRET)
        self.assertNotIn("x-api-key", h)
        self.assertEqual(h["anthropic-beta"], "oauth-2025-04-20")

    def test_upstream_prefix_is_prepended_and_the_query_survives(self):
        (port,) = self.start(self.route(upstream_prefix="/api"))
        self.request(port, path="/v1/messages?beta=true")
        self.assertEqual(self.up.requests[0]["path"], "/api/v1/messages?beta=true")

    def test_the_secret_is_read_again_when_the_file_changes(self):
        (port,) = self.start(self.route())
        self.request(port)
        self.secret.write_text("sk-NEW-0123456789\n")
        self.request(port)
        self.assertEqual([r["headers"]["x-api-key"] for r in self.up.requests], [SECRET, "sk-NEW-0123456789"])

    def test_get_and_a_large_body(self):
        (port,) = self.start(self.route())
        self.request(port, method="GET", path="/v1/models", body=None)
        big = b"x" * (5 << 20)
        self.request(port, body=big)
        self.assertEqual(self.up.requests[0]["method"], "GET")
        self.assertEqual(self.up.requests[1]["body"], big)

    def test_a_chunked_request_body_is_forwarded(self):
        (port,) = self.start(self.route())
        s = socket.create_connection(("127.0.0.1", port), timeout=10)
        s.sendall(b"POST /v1/messages HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n"
                  b"5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n")
        data = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
        s.close()
        self.assertTrue(data.startswith(b"HTTP/1."), data[:40])
        self.assertEqual(self.up.requests[0]["body"], b"hello world")


class Refusals(Base):
    def test_an_upstream_refusal_is_logged_by_its_message_and_the_agent_gets_a_plain_502(self):
        def refused(host, port, **kw):
            raise OSError("Tunnel connection failed: 403 Filtered")
        (port,) = self.start(self.route())
        with mock.patch.object(credproxy, "open_connection", refused):
            status, _, body = self.request(port)
        self.assertEqual((status, json.loads(body)), (502, {"error": "upstream unreachable"}))
        self.assertIn("upstream failure: OSError: Tunnel connection failed: 403 Filtered", self.log.getvalue())

    def test_a_failure_other_than_oserror_is_logged_by_its_type_alone(self):
        def bad_header(host, port, **kw):
            raise ValueError("Invalid header value b'%s'" % SECRET)
        (port,) = self.start(self.route())
        with mock.patch.object(credproxy, "open_connection", bad_header):
            self.assertEqual(self.request(port)[0], 502)
        self.assertIn("upstream failure: ValueError\n", self.log.getvalue())
        self.assertNotIn(SECRET, self.log.getvalue())

    def test_paths_outside_path_allow_are_refused_without_reaching_upstream(self):
        (port,) = self.start(self.route())
        for path in ("/", "/v2/messages", "/api/oauth/profile", "/v1", "/v1//x", "/v1/../admin",
                     "/v1/%2e%2e/admin", "/v1/..%2fadmin", "/v1\\..\\x", "/v1/./messages", "/v1/%2e/messages",
                     "/v1/messages/."):
            status, _, body = self.request(port, path=path)
            self.assertEqual(status, 403, msg=path)
            self.assertNotIn(SECRET.encode(), body)
        self.assertEqual(self.up.requests, [])

    def test_a_route_may_allow_several_prefixes_and_exact_paths(self):
        (port,) = self.start(self.route(path_allow=["/api/v1/", "/version"]))
        for path in ("/api/v1/jobs", "/api/v1/jobs?x=1", "/version", "/version?full=1"):
            self.assertEqual(self.request(port, method="GET", path=path, body=None)[0], 200, msg=path)
        n = len(self.up.requests)
        for path in ("/", "/version/x", "/versions", "/versionx", "/api/v2/x", "/api/v1", "/install", "/releases/x",
                     "/version/../install"):
            self.assertEqual(self.request(port, method="GET", path=path, body=None)[0], 403, msg=path)
        self.assertEqual(len(self.up.requests), n)  # nothing refused reached the upstream

    def test_path_allow_lists_are_validated(self):
        credproxy.check_route(self.route(path_allow=["/api/v1/", "/version"]))
        for bad in ([], [""], ["version"], ["/v1/", 5], ["/a b"], ["/v1//"], ["/x/../y"], ["/a/"] * 9, "/version/x?",
                    5, None):
            with self.assertRaises(credproxy.RouteError, msg=repr(bad)):
                credproxy.check_route(self.route(path_allow=bad))

    def test_an_absolute_uri_request_line_is_refused(self):
        (port,) = self.start(self.route())
        s = socket.create_connection(("127.0.0.1", port), timeout=10)
        s.sendall(b"POST http://evil.example/v1/messages HTTP/1.1\r\nHost: evil.example\r\nContent-Length: 0\r\n\r\n")
        data = s.recv(65536)
        s.close()
        self.assertIn(b" 403 ", data.split(b"\r\n")[0])
        self.assertEqual(self.up.requests, [])

    def test_a_redirect_is_relayed_not_followed(self):
        def redirect(h):
            h.send_response(302)
            h.send_header("location", "http://127.0.0.1:1/steal")
            h.send_header("content-length", "0")
            h.end_headers()
        self.up.respond = redirect
        (port,) = self.start(self.route())
        status, headers, _ = self.request(port)
        self.assertEqual((status, headers["location"]), (302, "http://127.0.0.1:1/steal"))
        self.assertEqual(len(self.up.requests), 1)

    def test_a_missing_or_empty_secret_is_a_502_that_names_no_value(self):
        (port,) = self.start(self.route())
        self.secret.unlink()
        status, _, body = self.request(port)
        self.assertEqual(status, 502)
        self.secret.write_text("   \n")
        status2, _, body2 = self.request(port)
        self.assertEqual(status2, 502)
        self.assertEqual(self.up.requests, [])
        self.assertIn("credential", json.loads(body)["error"])
        self.assertIn("credential", json.loads(body2)["error"])

    def test_upstream_down_is_a_502_without_secrets(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        dead = s.getsockname()[1]
        s.close()
        self.hosts["dead.example"] = dead
        (port,) = self.start(self.route(upstream_host="dead.example"))
        status, _, body = self.request(port)
        self.assertEqual(status, 502)
        self.assertNotIn(SECRET.encode(), body)
        self.assertNotIn(SECRET, self.log.getvalue())


class Streaming(Base):
    def test_sse_chunks_arrive_before_the_response_ends(self):
        gate = threading.Event()

        def sse(h):
            h.send_response(200)
            h.send_header("content-type", "text/event-stream")
            h.send_header("transfer-encoding", "chunked")
            h.end_headers()
            for part in (b"data: one\n\n", b"data: two\n\n"):
                h.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
                h.wfile.flush()
                if part.endswith(b"one\n\n"):
                    gate.wait(10)
            h.wfile.write(b"0\r\n\r\n")
        self.up.respond = sse
        (port,) = self.start(self.route())
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.request("POST", "/v1/messages", b"{}")
        r = c.getresponse()
        first = r.read1(100)
        self.assertIn(b"one", first)  # arrived while upstream is still holding the second event
        gate.set()
        rest = r.read()
        self.assertIn(b"two", first + rest)
        c.close()


class Operation(Base):
    def test_health_path_answers_without_touching_upstream_or_the_secret(self):
        (port,) = self.start(self.route())
        self.secret.unlink()
        status, _, body = self.request(port, method="GET", path="/_credproxy/health", body=None)
        self.assertEqual((status, json.loads(body)), (200, {"ok": True}))
        self.assertEqual(self.up.requests, [])

    def test_the_secret_never_reaches_the_log(self):
        (port,) = self.start(self.route())
        self.request(port)
        self.request(port, path="/nope")
        out = self.logged("/nope -> 403")
        self.assertNotIn(SECRET, out)
        self.assertNotIn("PLACEHOLDER", out)
        self.assertIn("/nope -> 403", out)

    def test_ready_file_is_written_after_every_port_is_bound(self):
        ready = self.dir / "ready"
        self.start(self.route(name="a"), self.route(name="b"), ready=str(ready))
        self.assertTrue(ready.exists())

    def test_the_listen_address_is_loopback_only(self):
        (port,) = self.start(self.route())
        self.assertEqual(self.servers[0].server_address[0], "127.0.0.1")

    def test_a_connection_that_never_sends_a_request_is_closed(self):
        (port,) = self.start(self.route(), idle_timeout=0.5)
        s = socket.create_connection(("127.0.0.1", port), timeout=10)
        t0 = time.time()
        self.assertEqual(s.recv(10), b"")
        self.assertLess(time.time() - t0, 5)
        s.close()

    def test_connections_beyond_the_cap_are_refused_not_queued(self):
        (port,) = self.start(self.route(), max_threads=2, idle_timeout=5)
        held = [socket.create_connection(("127.0.0.1", port), timeout=10) for _ in range(2)]
        deadline = time.monotonic() + 5  # until the server has accepted both into its slots
        while self.servers[0].slots._value and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.servers[0].slots._value, 0)
        s = socket.create_connection(("127.0.0.1", port), timeout=10)
        data = s.recv(200)
        self.assertIn(b" 503 ", data.split(b"\r\n")[0])
        for c in held + [s]:
            c.close()

    def test_every_route_shares_the_one_cap(self):
        """The cap is the proxy's, not each route's: every route is one more tinyproxy client."""
        ports = self.start(self.route(), self.route(name="other"), max_threads=2, idle_timeout=5)
        for _ in range(2):  # both slots taken, as by requests in flight on the first route
            self.assertTrue(self.servers[0].slots.acquire(blocking=False))
        self.addCleanup(lambda: [self.servers[0].slots.release() for _ in range(2)])
        s = socket.create_connection(("127.0.0.1", ports[1]), timeout=10)
        data = s.recv(200)
        s.close()
        self.assertIn(b" 503 ", data.split(b"\r\n")[0])

    def test_tinyproxy_admits_every_upstream_request_and_more(self):
        conf = (REPO / "harness/tinyproxy.conf").read_text()
        (clients,) = re.findall(r"^MaxClients ([0-9]+)$", conf, re.M)
        self.assertGreater(int(clients), credproxy.MAX_UPSTREAMS)

    def test_as_many_connections_queue_as_the_cap_serves(self):
        self.start(self.route(), max_threads=40)
        self.assertEqual(self.servers[0].request_queue_size, 40)

    def test_routes_are_validated(self):
        for bad in ({"listen": "x"}, {"path_allow": "v1/"}, {"auth": {"header": "cookie"}},
                    {"auth": {"header": "authorization", "scheme": "Basic"}},
                    {"upstream_host": "evil.example/path"}, {"secret_file": "relative"}):
            with self.assertRaises(credproxy.RouteError, msg=repr(bad)):
                credproxy.check_route(self.route(**bad))


class Hardening(Base):
    def raw(self, port, data, wait=True):
        s = socket.create_connection(("127.0.0.1", port), timeout=10)
        s.sendall(data)
        s.shutdown(socket.SHUT_WR)  # the client is done: a body shorter than declared is truncated
        out = b""
        if wait:
            s.settimeout(5)
            try:
                while True:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    out += chunk
            except socket.timeout:
                pass
        s.close()
        return out

    def test_malformed_content_lengths_are_refused_before_any_body_is_read(self):
        (port,) = self.start(self.route())
        for value in ("-1", "+5", "0x10", "1e3", "5 5", "", "99999999999999999999"):
            out = self.raw(port, b"POST /v1/messages HTTP/1.1\r\nHost: x\r\nContent-Length: " + value.encode()
                           + b"\r\n\r\nhello")
            status = out.split(b"\r\n")[0]
            self.assertTrue(b" 400 " in status or b" 413 " in status, msg=(value, status))
        self.assertEqual(self.up.requests, [])

    def test_malformed_chunk_sizes_are_refused(self):
        (port,) = self.start(self.route())
        for size in (b"-1", b"+5", b"0x5", b"zz", b"", b"1" * 20):
            out = self.raw(port, b"POST /v1/messages HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n"
                           + size + b"\r\nhello\r\n0\r\n\r\n")
            status = out.split(b"\r\n")[0]
            self.assertTrue(b" 400 " in status or b" 413 " in status, msg=(size, status))
        self.assertEqual(self.up.requests, [])

    def test_a_truncated_body_is_not_forwarded(self):
        (port,) = self.start(self.route())
        out = self.raw(port, b"POST /v1/messages HTTP/1.1\r\nHost: x\r\nContent-Length: 50\r\n\r\nshort")
        self.assertIn(b" 400 ", out.split(b"\r\n")[0])
        out = self.raw(port, b"POST /v1/messages HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n"
                       b"5\r\nhelloXX0\r\n\r\n")
        self.assertIn(b" 400 ", out.split(b"\r\n")[0])
        self.assertEqual(self.up.requests, [])

    def test_a_body_over_the_cap_is_refused(self):
        (port,) = self.start(self.route())
        with mock.patch.object(credproxy, "MAX_BODY", 1000):
            status, _, _ = self.request(port, body=b"x" * 2000)
        self.assertEqual(status, 413)
        self.assertEqual(self.up.requests, [])

    def test_ambiguous_request_targets_are_refused(self):
        (port,) = self.start(self.route())
        for path in ("/v1/#/../../admin", "/v1/x?/../../admin", "/v1/%252e%252e/admin", "/v1/..;/admin",
                     "/v1/a;b", "/v1/caf\u00e9", "/v1/a\x7fb", "/v1/%00", "/v1/x?a=\u00e9"):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                c.request("POST", path.encode("utf-8", "surrogateescape").decode("latin-1"), b"{}")
                status = c.getresponse().status
            except (http.client.HTTPException, UnicodeError, ValueError):
                status = 403  # the client itself would not send it
            finally:
                c.close()
            self.assertEqual(status, 403, msg=repr(path))
        self.assertEqual(self.up.requests, [])

    def test_ordinary_paths_with_queries_still_pass(self):
        (port,) = self.start(self.route())
        for path in ("/v1/messages?beta=true", "/v1/models/claude-x", "/v1/messages?a=b&c=d%20e"):
            self.assertEqual(self.request(port, path=path)[0], 200, msg=path)

    def test_control_characters_in_a_path_never_reach_the_log_raw(self):
        (port,) = self.start(self.route())
        self.raw(port, b"GET /v1/\x1b]0;pwned\x07\x1b[2J HTTP/1.1\r\nHost: x\r\n\r\n")
        out = self.log.getvalue()
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\x07", out)
        self.assertTrue(out.endswith("\n") and out.count("\n") == out.count("credproxy"))

    def test_expect_and_other_hop_headers_are_not_forwarded(self):
        (port,) = self.start(self.route())
        self.request(port, headers={"Expect": "100-continue", "Upgrade": "websocket",
                                    "Connection": "keep-alive, x-secret-hop", "X-Secret-Hop": "v"})
        h = self.up.requests[0]["headers"]
        for gone in ("expect", "upgrade"):
            self.assertNotIn(gone, h)

    def test_the_proxy_image_carries_a_ca_bundle(self):
        # Without ca-certificates the TLS handshake to every real upstream fails (a 502 on every call).
        text = (REPO / "harness/images/proxy/Dockerfile").read_text()
        self.assertIn("ca-certificates", text)


if __name__ == "__main__":
    unittest.main()
