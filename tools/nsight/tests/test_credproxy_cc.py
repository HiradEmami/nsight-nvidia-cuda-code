#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""credproxy's client_credentials strategy: the proxy holds a client id and secret, mints a bearer
token with an OAuth2 client_credentials grant, injects it, re-mints it before it expires and after a
401. The token endpoint and the upstream are fakes on loopback. A route that cannot mint answers 502
and affects no other route.
"""
import base64
import json
import unittest
from urllib.parse import parse_qs

from tests.helpers import Upstream, json_reply, ok
from tests.test_credproxy import Base, credproxy

CLIENT_ID = "client-TEST"
CLIENT_SECRET = "secret-TEST-0123456789"
SCOPE = "scope-research"
TOKEN_URL = "https://sso.example/token"


class ClientCredentials(Base):
    def setUp(self):
        super().setUp()
        self.token_status, self.lifetime, self.minted, self.token_field = 200, 3600, 0, True
        self.tok = Upstream(self.mint)
        self.addCleanup(self.tok.close)
        self.hosts["sso.example"] = self.tok.port
        self.hosts["svc.example"] = self.up.port
        self.creds = self.dir / "account.json"
        self.creds.write_text(json.dumps({"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET}))

    def mint(self, h):
        """The token endpoint's answer: a client_credentials token, or an error while
        token_status is not 200."""
        if self.token_status != 200:
            return json_reply(h, self.token_status,
                              {"error": "invalid_client", "error_description": "SECRET-BODY-DETAIL"})
        self.minted += 1
        body = {"token_type": "Bearer", "expires_in": self.lifetime}
        if self.token_field:
            body["access_token"] = "minted-token-%d" % self.minted
        json_reply(h, 200, body)

    def cc_route(self, **kw):
        r = {"name": "svc", "listen": 0, "upstream_host": "svc.example", "upstream_prefix": "", "path_allow": "/api/v1/",
             "auth": {"kind": "client_credentials", "token_url": TOKEN_URL, "scope": SCOPE},
             "credentials_file": str(self.creds), "fix": "nsight configure svc"}
        r.update(kw)
        return r

    def req(self, port, path="/api/v1/version", **kw):
        return self.request(port, method="GET", path=path, body=None, **kw)

    def store(self):
        return self.servers[-1].store

    # ---- the grant

    def test_the_token_is_minted_with_basic_auth_and_a_client_credentials_form(self):
        (port,) = self.start(self.cc_route())
        self.req(port)
        (t,) = self.tok.requests
        basic = base64.b64encode(("%s:%s" % (CLIENT_ID, CLIENT_SECRET)).encode()).decode()
        self.assertEqual(t["headers"]["authorization"], "Basic " + basic)
        self.assertEqual(t["headers"]["content-type"], "application/x-www-form-urlencoded")
        form = {k: v[0] for k, v in parse_qs(t["body"].decode()).items()}
        self.assertEqual((t["path"], form), ("/token", {"grant_type": "client_credentials", "scope": SCOPE}))

    def test_the_minted_token_replaces_whatever_the_agent_sent(self):
        (port,) = self.start(self.cc_route())
        self.req(port, headers={"authorization": "Bearer PLACEHOLDER-SVC-TOKEN", "x-api-key": "p"})
        (r,) = self.up.requests
        self.assertEqual(r["headers"]["authorization"], "Bearer minted-token-1")
        self.assertNotIn("x-api-key", r["headers"])
        self.assertEqual(r["headers"]["host"], "svc.example")

    def test_a_token_is_minted_once_and_reused(self):
        (port,) = self.start(self.cc_route())
        for _ in range(5):
            self.req(port)
        self.assertEqual(len(self.tok.requests), 1)

    def age(self, seconds):
        """Make the held token SECONDS older, as if that much time had passed since the mint."""
        self.store().minted_at -= seconds
        self.store().expires -= seconds

    def test_a_token_close_to_expiry_is_minted_again(self):
        self.lifetime = 600  # re-minted once less than half its life (300 s) is left
        (port,) = self.start(self.cc_route())
        self.req(port)
        self.age(400)
        self.req(port)
        self.assertEqual(len(self.tok.requests), 2)
        self.assertEqual(self.up.requests[1]["headers"]["authorization"], "Bearer minted-token-2")

    def test_a_401_right_after_a_mint_is_returned_not_retried(self):
        def always_401(h):
            h.send_response(401)
            h.send_header("content-length", "0")
            h.end_headers()
        self.up.respond = always_401
        (port,) = self.start(self.cc_route())
        statuses = [self.req(port)[0] for _ in range(5)]
        self.assertEqual(statuses, [401] * 5)
        self.assertEqual(len(self.tok.requests), 1)  # a fresh token is not the problem: the agent cannot force a mint

    def test_a_401_for_a_token_minted_a_while_ago_mints_a_new_one_and_replays(self):
        state = {"calls": []}

        def first_401(h):
            state["calls"].append(h.headers.get("authorization"))
            if len(state["calls"]) == 1:
                h.send_response(401)
                h.send_header("content-length", "0")
                h.end_headers()
            else:
                ok(h)
        (port,) = self.start(self.cc_route())
        self.req(port)  # mints the first token
        self.store().minted_at -= 3600  # it is an old token now
        state["calls"].clear()
        self.up.respond = first_401
        status, _, _ = self.req(port)
        self.assertEqual(status, 200)
        self.assertEqual(len(self.tok.requests), 2)
        self.assertEqual(state["calls"], ["Bearer minted-token-1", "Bearer minted-token-2"])

    # ---- failures

    def test_a_mint_the_server_refuses_is_a_clear_502_that_leaks_nothing(self):
        self.token_status = 401
        (port,) = self.start(self.cc_route())
        status, _, body = self.req(port)
        self.assertEqual(status, 502)
        self.assertIn("nsight configure svc", json.loads(body)["error"])
        self.assertEqual(self.up.requests, [])
        out = self.log.getvalue() + body.decode()
        for secret in (CLIENT_SECRET, CLIENT_ID, "SECRET-BODY-DETAIL"):
            self.assertNotIn(secret, out)
        self.assertIn("invalid_client", self.log.getvalue())  # the error code is logged, nothing else

    def test_an_unreachable_token_endpoint_is_a_502(self):
        del self.hosts["sso.example"]
        (port,) = self.start(self.cc_route())
        self.assertEqual(self.req(port)[0], 502)

    def test_a_route_that_cannot_mint_does_not_stop_the_proxy_or_another_route(self):
        self.token_status = 401
        r_cc = self.cc_route()
        r_static = self.route(name="claude")
        p_cc, p_static = self.start(r_cc, r_static)  # no CredentialError at start
        self.assertEqual(self.req(p_cc)[0], 502)
        self.assertEqual(self.request(p_static, path="/v1/messages")[0], 200)

    def test_a_failed_mint_while_the_token_is_still_good_serves_it_and_backs_off(self):
        self.lifetime = 600
        (port,) = self.start(self.cc_route())
        self.req(port)
        self.token_status = 503
        self.age(400)  # past half of its life, still valid
        statuses = [self.req(port)[0] for _ in range(4)]
        self.assertEqual(statuses, [200] * 4)
        self.assertEqual(len(self.tok.requests), 2)  # one failed attempt, then the endpoint is left alone

    def test_a_missing_or_malformed_credentials_file_is_a_502(self):
        (port,) = self.start(self.cc_route())
        for content in (None, "not json", "{}", json.dumps({"client_id": CLIENT_ID}),
                        json.dumps({"client_id": "", "client_secret": "x"})):
            if content is None:
                self.creds.unlink()
            else:
                self.creds.write_text(content)
            status, _, body = self.req(port)
            self.assertEqual(status, 502, content)
            self.assertIn("nsight configure svc", json.loads(body)["error"])
        self.assertEqual(self.tok.requests, [])

    def test_a_token_response_without_a_token_is_a_502(self):
        self.token_field = False
        (port,) = self.start(self.cc_route())
        self.assertEqual(self.req(port)[0], 502)

    def test_an_unusable_lifetime_falls_back_to_a_short_default(self):
        self.lifetime = "soon"
        (port,) = self.start(self.cc_route())
        self.assertEqual(self.req(port)[0], 200)
        self.assertEqual(self.req(port)[0], 200)
        self.assertEqual(len(self.tok.requests), 1)  # the default (5 minutes) outlasts these two requests

    def test_no_token_or_secret_reaches_the_log(self):
        (port,) = self.start(self.cc_route())
        self.req(port)
        out = self.log.getvalue()
        for secret in (CLIENT_SECRET, CLIENT_ID, "minted-token-1"):
            self.assertNotIn(secret, out)

    # ---- the route

    def test_client_credentials_routes_are_validated(self):
        credproxy.check_route(self.cc_route())
        for bad in ({"credentials_file": "relative"}, {"fix": ""}, {"fix": "x" * 200}, {"fix": "bad\nline"},
                    {"auth": {"kind": "client_credentials", "token_url": "http://sso.example/token", "scope": SCOPE}},
                    {"auth": {"kind": "client_credentials", "token_url": "https://sso.example/token?a=b", "scope": SCOPE}},
                    {"auth": {"kind": "client_credentials", "token_url": "https://u:p@sso.example/token", "scope": SCOPE}},
                    {"auth": {"kind": "client_credentials", "token_url": "https://sso.example:99999/token", "scope": SCOPE}},
                    {"auth": {"kind": "client_credentials", "token_url": TOKEN_URL, "scope": "a\nb"}},
                    {"auth": {"kind": "client_credentials", "token_url": TOKEN_URL, "scope": ""}},
                    {"auth": {"kind": "client_credentials", "token_url": TOKEN_URL}},
                    {"auth": {"kind": "client_credentials", "token_url": TOKEN_URL, "scope": SCOPE, "extra": 1}}):
            with self.assertRaises(credproxy.RouteError, msg=repr(bad)):
                credproxy.check_route({**self.cc_route(), **bad})
        r = self.cc_route()
        r.pop("credentials_file")
        with self.assertRaises(credproxy.RouteError):
            credproxy.check_route(r)


if __name__ == "__main__":
    unittest.main()
