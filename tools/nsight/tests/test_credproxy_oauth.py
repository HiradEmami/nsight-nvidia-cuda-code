#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""credproxy's oauth(codex) strategy: the proxy holds a ChatGPT login (auth.json), adds its access
token and account id, refreshes it before it expires, and on a 401 refreshes once and replays.
The token endpoint and the upstream are fakes on loopback.
"""
import base64
import json
import os
import stat
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from tests.helpers import Upstream, json_reply, ok
from tests.test_credproxy import Base, credproxy

DAY = 86400


def jwt(exp, tag="x"):
    def b64(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return "%s.%s.sig" % (b64({"alg": "none"}), b64({"exp": int(exp), "jti": tag}))


class LoginBase(Base):
    """A route over a ChatGPT login (auth.json): chatgpt.com is the upstream fake, auth.openai.com
    the token endpoint `tok`, which answers each refresh with a fresh login while token_status is
    200 and with token_error otherwise, after token_delay seconds."""

    def setUp(self):
        super().setUp()
        self.token_status, self.token_error, self.token_delay, self.refreshed = 200, "invalid_grant", 0, 0
        self.tok = Upstream(self.refresh)
        self.addCleanup(self.tok.close)
        self.hosts.update({"chatgpt.com": self.up.port, "auth.openai.com": self.tok.port})
        self.auth = self.dir / "auth.json"
        self.write_login(jwt(time.time() + 9 * DAY, "at0"), "rt-0")

    def refresh(self, h):
        time.sleep(self.token_delay)
        if self.token_status != 200:
            return json_reply(h, self.token_status,
                              {"error": self.token_error, "error_description": "SECRET-BODY-DETAIL"})
        self.refreshed += 1
        json_reply(h, 200, {"access_token": jwt(time.time() + 10 * DAY, "at%d" % self.refreshed),
                            "id_token": jwt(time.time() + 3600, "id%d" % self.refreshed),
                            "refresh_token": "rt-new-%d" % self.refreshed, "expires_in": 864000,
                            "token_type": "Bearer"})

    def grants(self):
        """The refresh requests the token endpoint was sent."""
        return [json.loads(r["body"]) for r in self.tok.requests]

    def login_route(self, **kw):
        r = self.route(name="codex", upstream_host="chatgpt.com", path_allow="/backend-api/codex/",
                       auth={"kind": "oauth"}, credentials_file=str(self.auth))
        r.pop("secret_file")
        r.update(kw)
        return r

    def req(self, port, path="/backend-api/codex/responses", **kw):
        return self.request(port, path=path, **kw)

    def stored(self):
        return json.loads(self.auth.read_text())


class OAuth(LoginBase):
    def write_login(self, access, refresh, account="acct-1", extra=None):
        d = {"auth_mode": "chatgpt", "OPENAI_API_KEY": None,
             "tokens": {"id_token": jwt(time.time() + 3600, "id0"), "access_token": access,
                        "refresh_token": refresh, "account_id": account},
             "last_refresh": "2026-11-01T00:00:00Z"}
        d.update(extra or {})
        self.auth.write_text(json.dumps(d))
        os.chmod(self.auth, 0o600)

    # ---- injection

    def test_a_fresh_token_is_injected_with_the_account_id_and_nothing_is_refreshed(self):
        (port,) = self.start(self.login_route())
        access = self.stored()["tokens"]["access_token"]
        self.req(port, headers={"authorization": "Bearer PLACEHOLDER-LOGIN", "chatgpt-account-id": "agent-says",
                                "x-api-key": "p", "originator": "codex_cli_rs"})
        (r,) = self.up.requests
        self.assertEqual(r["headers"]["authorization"], "Bearer " + access)
        self.assertEqual(r["headers"]["chatgpt-account-id"], "acct-1")
        self.assertNotIn("x-api-key", r["headers"])
        self.assertEqual(r["headers"]["originator"], "codex_cli_rs")
        self.assertEqual(self.tok.requests, [])

    # ---- refresh

    def test_a_token_near_expiry_is_refreshed_once_and_the_login_file_is_rotated(self):
        self.write_login(jwt(time.time() + 2 * DAY, "old"), "rt-0")
        (port,) = self.start(self.login_route())
        self.req(port)
        self.assertEqual(self.grants(), [{"client_id": "app_EMoamEEZ73f0CkXaXp7hrann",
                                              "grant_type": "refresh_token",
                                              "refresh_reason": "proactive_expiry", "refresh_token": "rt-0"}])
        new = self.stored()
        self.assertEqual(new["tokens"]["refresh_token"], "rt-new-1")
        self.assertEqual(self.up.requests[0]["headers"]["authorization"], "Bearer " + new["tokens"]["access_token"])
        self.assertEqual((new["auth_mode"], new["tokens"]["account_id"]), ("chatgpt", "acct-1"))
        self.assertNotEqual(new["last_refresh"], "2026-11-01T00:00:00Z")
        self.assertEqual(stat.S_IMODE(self.auth.stat().st_mode), 0o600)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir() if p.name.startswith(".") and p.name.endswith(".tmp")), [])
        self.req(port)
        self.assertEqual(len(self.tok.requests), 1)  # the new token is good for days

    def test_parallel_requests_with_an_expired_token_cause_exactly_one_refresh(self):
        self.write_login(jwt(time.time() - 100, "stale"), "rt-0")
        self.token_delay = 0.3
        (port,) = self.start(self.login_route())
        with ThreadPoolExecutor(12) as pool:
            statuses = list(pool.map(lambda _: self.req(port)[0], range(12)))
        self.assertEqual(statuses, [200] * 12)
        self.assertEqual(len(self.tok.requests), 1)
        self.assertEqual({r["headers"]["authorization"] for r in self.up.requests},
                         {"Bearer " + self.stored()["tokens"]["access_token"]})

    def test_a_401_refreshes_once_and_replays_the_request(self):
        seen = []

        def first_401(h):
            seen.append(h.headers.get("authorization"))
            if len(seen) == 1:
                h.send_response(401)
                h.send_header("content-length", "0")
                h.end_headers()
            else:
                ok(h)
        self.up.respond = first_401
        (port,) = self.start(self.login_route())
        status, _, _ = self.req(port, body=b'{"input": "hello"}')
        self.assertEqual(status, 200)
        self.assertEqual(len(self.tok.requests), 1)
        self.assertEqual(len(self.up.requests), 2)
        self.assertNotEqual(seen[0], seen[1])
        self.assertEqual(self.up.requests[0]["body"], self.up.requests[1]["body"])

    def test_a_401_for_a_token_someone_else_already_replaced_does_not_refresh(self):
        old = self.stored()["tokens"]["access_token"]
        newer = jwt(time.time() + 9 * DAY, "newer")
        state = {"n": 0}

        def respond(h):
            state["n"] += 1
            if state["n"] == 1:
                self.write_login(newer, "rt-newer")  # another proxy refreshed meanwhile
                h.send_response(401)
                h.send_header("content-length", "0")
                h.end_headers()
            else:
                ok(h)
        self.up.respond = respond
        (port,) = self.start(self.login_route())
        self.assertEqual(self.req(port)[0], 200)
        self.assertEqual(self.tok.requests, [])
        self.assertEqual(self.up.requests[1]["headers"]["authorization"], "Bearer " + newer)
        self.assertNotEqual(old, newer)

    def test_a_refresh_the_server_refuses_is_a_clear_502_that_leaks_nothing(self):
        (port,) = self.start(self.login_route())
        self.write_login(jwt(time.time() - 100, "stale"), "rt-0")
        self.token_status = 400
        status, _, body = self.req(port)
        self.assertEqual(status, 502)
        self.assertIn("nsight configure codex", json.loads(body)["error"])
        self.assertEqual(self.up.requests, [])
        out = self.log.getvalue() + body.decode()
        for secret in ("rt-0", "SECRET-BODY-DETAIL", self.stored()["tokens"]["access_token"]):
            self.assertNotIn(secret, out)
        self.assertIn("invalid_grant", self.log.getvalue())  # the error code is logged, nothing else
        self.assertEqual(self.stored()["tokens"]["refresh_token"], "rt-0")

    def test_a_failed_write_keeps_the_rotated_token_in_memory_and_retries_it(self):
        (port,) = self.start(self.login_route())
        self.write_login(jwt(time.time() - 100, "stale"), "rt-0")
        real = os.replace
        calls = {"n": 0}

        def flaky(src, dst):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("disk full")
            return real(src, dst)
        with mock.patch("os.replace", flaky):
            self.assertEqual(self.req(port)[0], 200)
            self.assertEqual(self.stored()["tokens"]["refresh_token"], "rt-0")  # file untouched, not corrupted
            self.assertEqual(self.req(port)[0], 200)
        self.assertEqual(len(self.tok.requests), 1)  # the lost-write token was not re-spent
        self.assertEqual(self.stored()["tokens"]["refresh_token"], "rt-new-1")
        self.assertEqual(sorted(p.name for p in self.dir.iterdir() if p.name.startswith(".") and p.name.endswith(".tmp")), [])

    def test_a_missing_or_malformed_login_file_is_a_502(self):
        (port,) = self.start(self.login_route())
        for content in (None, "not json", "{}", json.dumps({"tokens": {}})):
            if content is None:
                self.auth.unlink()
            else:
                self.auth.write_text(content)
            status, _, body = self.req(port)
            self.assertEqual(status, 502, msg=content)
            self.assertIn("credential", json.loads(body)["error"])
        self.assertEqual(self.up.requests, [])

    def test_the_background_refresher_renews_a_token_before_any_request_needs_it(self):
        self.write_login(jwt(time.time() + 1 * DAY, "soon"), "rt-0")
        self.start(self.login_route(), refresh_every=0.2)
        for _ in range(50):  # the request is recorded before the proxy has written the new login
            if self.tok.requests and self.stored()["tokens"]["refresh_token"] != "rt-0":
                break
            time.sleep(0.1)
        self.assertEqual(len(self.tok.requests), 1)
        self.assertEqual(self.stored()["tokens"]["refresh_token"], "rt-new-1")

    def test_no_token_material_reaches_the_log(self):
        self.write_login(jwt(time.time() + 1 * DAY, "soon"), "rt-secret-0")
        (port,) = self.start(self.login_route())
        self.req(port)
        out = self.log.getvalue()
        for secret in ("rt-secret-0", "rt-new-1", self.stored()["tokens"]["access_token"], "acct-1"):
            self.assertNotIn(secret, out)

    def test_oauth_routes_are_validated(self):
        base = self.login_route()
        credproxy.check_route(base)
        for bad in ({"credentials_file": "relative"}, {"auth": {"kind": "oauth", "profile": "other"}},
                    {"auth": {"kind": "magic"}},
                    # a login goes only to the host it belongs to
                    {"upstream_host": "evil.example"}, {"upstream_host": "chatgpt.com.evil.example"},
                    {"upstream_host": "auth.openai.com"}):
            with self.assertRaises(credproxy.RouteError, msg=repr(bad)):
                credproxy.check_route({**base, **bad})
        r = dict(base)
        r.pop("credentials_file")
        with self.assertRaises(credproxy.RouteError):
            credproxy.check_route(r)


    # ---- start: a login that cannot be used stops the proxy, so the pod never reports ready

    def test_a_dead_login_stops_the_proxy_from_starting_and_names_the_fix(self):
        self.write_login(jwt(time.time() - 60, "dead"), "rt-0")
        self.token_status = 400
        ready = self.dir / "ready"
        with self.assertRaisesRegex(credproxy.CredentialError, "nsight configure codex"):
            self.start(self.login_route(), ready=str(ready))
        self.assertFalse(ready.exists())

    def test_a_usable_login_reports_ready_without_calling_the_token_endpoint(self):
        ready = self.dir / "ready"
        self.start(self.login_route(), ready=str(ready))
        self.assertTrue(ready.exists())
        self.assertEqual(self.tok.requests, [])

    def test_a_login_due_for_refresh_is_refreshed_before_ready(self):
        self.write_login(jwt(time.time() + 2 * DAY, "old"), "rt-0")
        ready = self.dir / "ready"
        self.start(self.login_route(), ready=str(ready))
        self.assertTrue(ready.exists())
        self.assertEqual(len(self.tok.requests), 1)

    def test_a_failing_refresh_with_a_good_token_still_starts(self):
        self.write_login(jwt(time.time() + 2 * DAY, "old"), "rt-0")
        self.token_status = 400
        ready = self.dir / "ready"
        self.start(self.login_route(), ready=str(ready))
        self.assertTrue(ready.exists())


if __name__ == "__main__":
    unittest.main()
