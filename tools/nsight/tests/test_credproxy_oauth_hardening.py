#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""credproxy's login handling under the conditions a review found it weak in: a refresh that fails
while the token is still good, two proxies on one login, an upstream that answers 401 forever, a
token whose lifetime is shorter than the refresh margin, and odd token-endpoint answers.
"""
import base64
import json
import os
import stat
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from tests.test_credproxy import credproxy
from tests.test_credproxy_oauth import DAY, LoginBase, jwt


def jwt_iat(exp, iat, tag="x"):
    def b64(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return "%s.%s.sig" % (b64({"alg": "none"}), b64({"exp": int(exp), "iat": int(iat), "jti": tag}))


class Hardening(LoginBase):
    def write_login(self, access, refresh, account="acct-1"):
        self.auth.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {
            "id_token": "i.d.t", "access_token": access, "refresh_token": refresh, "account_id": account}}))
        os.chmod(self.auth, 0o600)

    # 1. a refresh that fails while the token is still good must not take the agent down
    def test_a_failing_early_refresh_serves_the_current_token_and_backs_off(self):
        self.write_login(jwt(time.time() + 4 * DAY, "still-good"), "rt-0")
        self.token_status = 503
        (port,) = self.start(self.login_route())
        good = self.stored()["tokens"]["access_token"]
        statuses = [self.req(port)[0] for _ in range(4)]
        self.assertEqual(statuses, [200] * 4)
        self.assertEqual({r["headers"]["authorization"] for r in self.up.requests}, {"Bearer " + good})
        self.assertEqual(len(self.tok.requests), 1)  # one attempt, then it leaves the token endpoint alone

    def test_an_expired_token_whose_refresh_fails_is_still_a_502(self):
        (port,) = self.start(self.login_route())
        self.write_login(jwt(time.time() - 10, "dead"), "rt-0")
        self.token_status = 503
        self.assertEqual(self.req(port)[0], 502)

    # 2. two proxies on one login
    def test_two_proxies_on_one_login_spend_the_refresh_token_once(self):
        self.token_delay = 0.3
        a, b = self.login_route(), self.login_route(name="codex")
        with mock.patch.object(credproxy, "LoginStore", wraps=credproxy.LoginStore):
            (pa,) = self.start(a)
            (pb,) = self.start(b)
        self.write_login(jwt(time.time() - 10, "stale"), "rt-0")  # due after both are up
        with ThreadPoolExecutor(2) as pool:
            statuses = list(pool.map(lambda port: self.req(port)[0], (pa, pb, pa, pb)))
        self.assertEqual(statuses, [200] * 4)
        self.assertEqual([g["refresh_token"] for g in self.grants()], ["rt-0"])

    def test_a_refresh_the_server_rejects_adopts_a_login_another_proxy_just_wrote(self):
        self.write_login(jwt(time.time() - 10, "stale"), "rt-0")
        newer = jwt(time.time() + 9 * DAY, "from-elsewhere")
        outer = self

        self.token_status = 400  # invalid_grant: the token was already spent by someone else
        real_open = credproxy.open_connection

        def racing(*a, **kw):
            outer.write_login(newer, "rt-elsewhere")  # the winner's write lands while ours is in flight
            return real_open(*a, **kw)
        with mock.patch.object(credproxy, "open_connection", racing):
            (port,) = self.start(self.login_route())
            status, _, _ = self.req(port)
        self.assertEqual(status, 200)
        self.assertEqual(self.up.requests[0]["headers"]["authorization"], "Bearer " + newer)

    # 3. the agent cannot make the proxy refresh on every request
    def test_an_upstream_that_always_answers_401_causes_at_most_one_refresh(self):
        def always_401(h):
            h.send_response(401)
            h.send_header("content-length", "0")
            h.end_headers()
        self.up.respond = always_401
        (port,) = self.start(self.login_route())
        statuses = [self.req(port)[0] for _ in range(10)]
        self.assertEqual(statuses, [401] * 10)
        self.assertLessEqual(len(self.tok.requests), 1)

    # 4. a token that lives less than the refresh margin
    def test_a_short_lived_token_is_refreshed_at_half_its_life_not_on_every_request(self):
        now = time.time()
        self.write_login(jwt_iat(now + 86400, now, "short"), "rt-0")  # 1 day: refresh margin would be 5
        (port,) = self.start(self.login_route())
        for _ in range(5):
            self.req(port)
        self.assertEqual(self.tok.requests, [])
        self.write_login(jwt_iat(now + 36000, now - 50000, "old-short"), "rt-0")  # past half of its life
        self.req(port)
        self.assertEqual(len(self.tok.requests), 1)

    # 5. odd token-endpoint answers
    def test_a_token_endpoint_that_answers_with_json_that_is_not_an_object_is_a_502(self):
        self.write_login(jwt(time.time() - 10, "stale"), "rt-0")
        (port,) = self.start(self.login_route())
        with mock.patch.object(credproxy.json, "loads", wraps=credproxy.json.loads) as loads:
            real = credproxy.json.loads
            loads.side_effect = lambda raw, *a, **k: [1, 2] if raw.startswith(b'{"access_token"') else real(raw, *a, **k)
            status, _, body = self.req(port)
        self.assertEqual(status, 502)
        self.assertIn("credential", json.loads(body)["error"])

    def test_the_refresher_survives_an_unexpected_error(self):
        self.write_login(jwt(time.time() + 1 * DAY, "soon"), "rt-0")
        calls = {"n": 0}
        real = credproxy.LoginStore.credentials

        def boom(self, rejected=None):
            calls["n"] += 1
            if calls["n"] == 2:  # the first call is the check at start
                raise RuntimeError("unexpected")
            return real(self, rejected)
        with mock.patch.object(credproxy.LoginStore, "credentials", boom):
            self.start(self.login_route(), refresh_every=0.2)
            for _ in range(50):
                if calls["n"] >= 3:
                    break
                time.sleep(0.1)
        self.assertGreaterEqual(calls["n"], 3)

    # 7. a stale in-memory login must not overwrite a newer one
    def test_a_login_kept_in_memory_after_a_failed_write_yields_to_a_newer_file(self):
        self.write_login(jwt(time.time() - 10, "stale"), "rt-0")
        (port,) = self.start(self.login_route())
        real = os.replace
        calls = {"n": 0}

        def flaky(src, dst):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("disk full")
            return real(src, dst)
        with mock.patch("os.replace", flaky):
            self.assertEqual(self.req(port)[0], 200)
            newer = jwt(time.time() + 9 * DAY, "operator-relogin")
            self.write_login(newer, "rt-operator")  # the operator installed a fresh login meanwhile
            self.assertEqual(self.req(port)[0], 200)
        self.assertEqual(self.stored()["tokens"]["refresh_token"], "rt-operator")
        self.assertEqual(self.up.requests[-1]["headers"]["authorization"], "Bearer " + newer)

    # 8. a login the proxy could not write would be lost
    def test_a_read_only_credentials_directory_stops_the_proxy_from_starting(self):
        os.chmod(self.dir, 0o500)
        self.addCleanup(os.chmod, self.dir, 0o700)
        if os.access(self.dir, os.W_OK):
            self.skipTest("the directory stays writable (running as root?)")
        with self.assertRaises(credproxy.RouteError) as cm:
            credproxy.serve([self.login_route()])
        self.assertIn("writable", str(cm.exception))

    # 9. temp files
    def test_a_stale_temp_file_from_a_killed_refresh_is_removed_at_start(self):
        old = self.dir / ".auth.json.1.2.tmp"
        old.write_text("{\"tokens\": \"half written refresh token\"}")
        os.utime(old, (time.time() - 3600, time.time() - 3600))
        fresh = self.dir / ".auth.json.9.9.tmp"
        fresh.write_text("{}")  # may belong to a refresh in flight in another proxy
        self.start(self.login_route())
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())

    def test_the_rewritten_login_is_never_world_readable_even_for_a_moment(self):
        self.write_login(jwt(time.time() - 10, "stale"), "rt-0")
        modes = []
        real = credproxy.os.fsync

        def watch(fd):
            modes.append(stat.S_IMODE(os.fstat(fd).st_mode))
            return real(fd)
        with mock.patch.object(credproxy.os, "fsync", watch):
            (port,) = self.start(self.login_route())
            self.req(port)
        self.assertTrue(modes and all(m == 0o600 for m in modes[:1]))


if __name__ == "__main__":
    unittest.main()
