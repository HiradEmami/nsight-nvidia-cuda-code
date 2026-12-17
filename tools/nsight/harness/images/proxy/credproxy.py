#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""credproxy: the agent's model credentials live here, not in the agent.

Runs in the proxy container beside tinyproxy. For each route in the routes file it listens on a
loopback port and forwards the agent's requests to one fixed upstream, replacing whatever
credential the agent sent (a placeholder) with the real one read from a file only this container
has. The agent can use the credential through the proxy; it cannot read it.

  credproxy.py ROUTES.json         (env CREDPROXY_READY=<file>: created once every port is bound)

ROUTES.json is {"routes": [ROUTE, ...]}; a ROUTE is
  name             label for log lines
  listen           loopback port
  upstream_host    host or host:port (always reached over TLS, through tinyproxy's CONNECT)
  upstream_prefix  path prepended to every request ("" or "/api")
  path_allow       the only paths the route serves: a path prefix ("/v1/") or an exact path ("/version"),
                   or a list of them
  auth             {"header": "x-api-key"} or {"header": "authorization", "scheme": "Bearer"} (static), or
                   {"kind": "oauth"}: a ChatGPT login this process refreshes, or
                   {"kind": "client_credentials", "token_url": https URL, "scope": SCOPE}: a bearer token
                   this process mints with an OAuth2 client_credentials grant (Basic auth) and re-mints
  secret_file      static: absolute path of the file holding the credential
  credentials_file oauth: absolute path of the login file (auth.json), in a directory this process
                   may write (refreshes replace the file by rename); client_credentials: the JSON
                   {"client_id", "client_secret"}, read-only
  fix              client_credentials: the command an error message names ("nsight configure svc")
  usage            optional {"format": "anthropic"|"openai", "path": "/v1/messages", "require_counters": bool,
                   "report_cost": bool (optional, default false)}: count the tokens of this route's
                   generation responses (below); report_cost also records the cost the provider reports

Every request: the path must be inside path_allow (no absolute URIs, no dot segments); the agent's
authorization, x-api-key, api-key, proxy-authorization, cookie and chatgpt-account-id headers are
dropped; Host is the upstream's; redirects are relayed, never followed. A request body is read
whole (at most MAX_BODY, 64 MiB) before it is forwarded; a response streams.
Errors are small JSON bodies that name no secret and no upstream detail. Logs carry method, path
(no query) and status, never a header or a body. Stdlib only.

Counting (routes with usage): a POST to exactly usage.path (query ignored) is sent upstream with
Accept-Encoding: identity, and the bytes of its 2xx response are fed, as they are relayed, to a
parser (usage_tap) whose token counts go to counts.json in the counters directory (env
CREDPROXY_COUNTERS_DIR, default /var/lib/nsight-counters; see counters.py). The relayed bytes are the
same with or without counting, and a parser failure only loses the count. A response is complete
once its upstream body was read to the end or its last usage event (message_stop; response.completed,
.incomplete or .failed) was read, whatever the client did after; one cut off before (client hang-up,
upstream cut) counts as incomplete. A counters directory that
cannot be written stops the proxy when require_counters is true, and otherwise turns counting off.
"""
import base64
import contextlib
import fcntl
import http.client
import json
import os
import re
import selectors
import signal
import sys
import tempfile
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlencode, urlsplit

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:  # the sibling modules, also when this file is loaded by path
    sys.path.insert(0, _HERE)
import counters  # noqa: E402
import usage_tap  # noqa: E402

TINYPROXY = ("127.0.0.1", 8118)
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection",
       "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length", "expect"}
STRIP = {"authorization", "x-api-key", "api-key", "proxy-authorization", "cookie", "chatgpt-account-id"}
MAX_BODY = 64 << 20
# The upstream requests in flight at once, over every route: each is one tinyproxy client, and
# tinyproxy.conf's MaxClients is this plus room for the agent's own HTTPS_PROXY requests.
MAX_UPSTREAMS = 64
CONTENT_LENGTH = re.compile(r"[0-9]{1,12}")
CHUNK_SIZE = re.compile(rb"[0-9A-Fa-f]{1,8}")
HEALTH = "/_credproxy/health"
# The one login this proxy refreshes, a ChatGPT login (Codex). Fixed here, read from Codex 0.167.0's
# own client: a route cannot name another token endpoint or send the token to another host.
TOKEN_URL = "https://auth.openai.com/oauth/token"
CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"  # Codex's public OAuth client, not a secret
LOGIN_UPSTREAM = "chatgpt.com"
REFRESH_MARGIN = 5 * 24 * 3600  # seconds: a token with less than this left is refreshed
FIX = "nsight configure codex"
MINT_DEFAULT_LIFETIME = 300  # seconds: a token response that names no usable lifetime
COUNTERS_DIR = "/var/lib/nsight-counters"
UNPARSED_LOG_EVERY = 60  # seconds: at most one "could not be measured" line this often
DRAIN_WAIT = 1.5  # seconds SIGTERM waits for counted responses in flight (entrypoint.sh waits 2 s)


class RouteError(Exception):
    pass


class CredentialError(Exception):
    pass


def check_route(r):
    """Validate one route (the routes file is the host's, but it is data: refuse a bad one)."""
    def need(ok, msg):
        if not ok:
            raise RouteError("route %r: %s" % (r.get("name"), msg))
    need(isinstance(r.get("name"), str) and re.fullmatch(r"[a-z][a-z0-9-]{0,31}", r["name"]), "bad name")
    need(isinstance(r.get("listen"), int) and not isinstance(r["listen"], bool) and 0 <= r["listen"] < 65536,
         "listen must be a port")
    need(isinstance(r.get("upstream_host"), str)
         and re.fullmatch(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:[0-9]{1,5})?", r["upstream_host"]),
         "upstream_host must be host[:port]")
    need(isinstance(r.get("upstream_prefix", ""), str)
         and re.fullmatch(r"(/[A-Za-z0-9._~-]+)*", r.get("upstream_prefix", "")), "bad upstream_prefix")
    allow = r.get("path_allow")
    allow = [allow] if isinstance(allow, str) else allow
    need(isinstance(allow, list) and 1 <= len(allow) <= 8
         and all(isinstance(a, str) and re.fullmatch(r"/([A-Za-z0-9._~-]+/)*|(/[A-Za-z0-9._~-]+)+", a) for a in allow)
         and not any(seg in (".", "..") for a in allow for seg in a.split("/")),
         "path_allow must be /x/ prefixes or /x exact paths")
    auth = r.get("auth")
    need(isinstance(auth, dict), "bad auth")
    if auth.get("kind") == "oauth":
        need(auth == {"kind": "oauth"}, "bad oauth auth")
        need(isinstance(r.get("credentials_file"), str) and r["credentials_file"].startswith("/"),
             "credentials_file must be absolute")
        need(r.get("upstream_host") == LOGIN_UPSTREAM, "a login may only be sent to %s" % LOGIN_UPSTREAM)
    elif auth.get("kind") == "client_credentials":
        need(set(auth) == {"kind", "token_url", "scope"}, "bad client_credentials auth")
        u = urlsplit(auth["token_url"]) if isinstance(auth["token_url"], str) else None
        try:
            port = u.port if u else None
        except ValueError:
            port = -1
        need(u is not None and u.scheme == "https" and not (u.username or u.password or u.query or u.fragment)
             and re.fullmatch(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?", u.hostname or "")
             and (port is None or 0 < port < 65536) and re.fullmatch(r"(/[A-Za-z0-9._~-]+)*", u.path),
             "token_url must be https://host[:port][/path]")
        need(isinstance(auth["scope"], str) and re.fullmatch(r"[!-~]+( [!-~]+)*", auth["scope"]), "bad scope")
        need(isinstance(r.get("credentials_file"), str) and r["credentials_file"].startswith("/"),
             "credentials_file must be absolute")
        need(isinstance(r.get("fix"), str) and re.fullmatch(r"[ -~]{1,80}", r["fix"]), "bad fix")
    else:
        need("kind" not in auth and auth.get("header") in ("x-api-key", "authorization"), "bad auth header")
        if auth["header"] == "authorization":
            need(auth.get("scheme") == "Bearer", "authorization needs scheme Bearer")
        need(isinstance(r.get("secret_file"), str) and r["secret_file"].startswith("/"),
             "secret_file must be absolute")
    if "usage" in r:
        u = r["usage"]
        need(isinstance(u, dict) and set(u) - {"report_cost"} == {"format", "path", "require_counters"}
             and isinstance(u["format"], str) and u["format"] in usage_tap.BUCKETS
             and isinstance(u["path"], str) and re.fullmatch(r"(/[A-Za-z0-9._~-]+)+", u["path"])
             and not any(seg in (".", "..") for seg in u["path"].split("/"))
             and isinstance(u["require_counters"], bool)
             and isinstance(u.get("report_cost", False), bool),
             'usage must be {"format": "anthropic"|"openai", "path": "/x", "require_counters": bool, '
             '"report_cost": bool (optional)}')
    return r


def printable(text, limit=200):
    """TEXT with every non-printable or non-ASCII character escaped: it came from the agent, and
    log lines reach the operator's terminal."""
    return text[:limit].encode("unicode_escape").decode("ascii")


def failure(e):
    """What a log line says about exception E: an OSError's message too (a tunnel's status line, a
    TLS or DNS reason, which carry no header), any other exception by its type alone (one can
    quote a header value, and so the credential)."""
    if isinstance(e, OSError) and str(e):
        return "%s: %s" % (type(e).__name__, printable(str(e)))
    return type(e).__name__


def log(route, method, path, status, started):
    sys.stderr.write("credproxy %s %s %s -> %s (%d ms)\n" % (
        route["name"], printable(method, 20), printable(path.split("?", 1)[0]), status,
        (time.monotonic() - started) * 1000))
    sys.stderr.flush()


def read_secret(route):
    try:
        with open(route["secret_file"]) as f:
            secret = f.read().strip()
    except OSError:
        sys.stderr.write("credproxy %s: cannot read the secret file\n" % route["name"])
        raise CredentialError("credential unavailable") from None
    if not secret or not secret.isascii() or "\r" in secret or "\n" in secret:
        sys.stderr.write("credproxy %s: the secret file is empty or malformed\n" % route["name"])
        raise CredentialError("credential unavailable")
    return secret


def open_connection(host, port, connect_timeout=15, read_timeout=600):
    """A TLS connection to HOST:PORT through tinyproxy's CONNECT, the only way out of this pod."""
    conn = http.client.HTTPSConnection(*TINYPROXY, timeout=connect_timeout)
    conn.set_tunnel(host, port or 443)
    conn.connect()
    conn.sock.settimeout(read_timeout)
    return conn


def jwt_claims(token):
    """The claims of a JWT as a dict ({} if it is not one). Not verified: only used to decide when
    to refresh."""
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        claims = json.loads(base64.urlsafe_b64decode(part))
        return claims if isinstance(claims, dict) else {}
    except (IndexError, ValueError, AttributeError, TypeError):
        return {}


def jwt_expiry(token):
    exp = jwt_claims(token).get("exp")
    return float(exp) if isinstance(exp, (int, float)) and not isinstance(exp, bool) else None


class LoginStore:
    """A refreshable login (a vendor's auth.json) that this process shares with others.

    Reading is lock-free (the file is only ever replaced by rename). A refresh runs under a thread
    lock and an flock on a lock file beside the login, so proxies of different pods (a session and its
    review pod) take turns: whoever comes second re-reads the file and finds the new login instead of
    spending the old refresh token again. A refresh the server refuses is answered by adopting a login
    another proxy wrote meanwhile. If writing the refreshed login fails, the new tokens stay in memory
    (the old refresh token may already be spent) and the write is retried, unless a newer login has
    appeared in the file. A refresh that fails while the current access token is still good is not an
    error: the token is served and the endpoint is left alone for a while."""

    BACKOFF = 600          # seconds without a proactive refresh attempt after one fails
    SUPPRESS_401 = 60      # a 401 does not cause a refresh within this long of the last one
    MAX_401_REFRESHES = 6  # per hour

    def __init__(self, route):
        self.route = route
        self.path = route["credentials_file"]
        self.lock = threading.Lock()
        self.pending = None
        self.pending_base = None
        self.backoff_until = 0.0
        self.refreshes = []
        self.stopped = threading.Event()
        self.dirname, self.base = os.path.split(self.path)
        if not os.access(self.dirname, os.W_OK | os.X_OK):
            raise RouteError("route %r: the credentials directory must be writable (a refresh replaces the "
                             "login file); mount it read-write" % route["name"])
        self._remove_stale_temp_files()

    def _remove_stale_temp_files(self):
        """Leftovers of a refresh that was killed mid-write (they hold a refresh token)."""
        try:
            names = os.listdir(self.dirname)
        except OSError:
            return
        for name in names:
            if name.startswith("." + self.base + ".") and name.endswith(".tmp"):
                path = os.path.join(self.dirname, name)
                try:
                    if time.time() - os.stat(path).st_mtime > 600:
                        os.unlink(path)
                except OSError:
                    pass

    eager = True  # a login that cannot be used stops the proxy at start, and is renewed in the background

    def _fail(self, why):
        sys.stderr.write("credproxy %s: %s\n" % (self.route["name"], why))
        raise CredentialError("credential unavailable: run '%s'" % FIX)

    def headers(self, rejected=None):
        """The credential headers for one request, and the token they carry (for a 401 retry)."""
        access, account = self.credentials(rejected)
        return {"Authorization": "Bearer " + access, "ChatGPT-Account-Id": account}, access

    def _read(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
            t = d["tokens"]
            ok = all(isinstance(t.get(k), str) and t[k] for k in ("access_token", "refresh_token", "account_id"))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            ok = False
        if not ok:
            self._fail("cannot read a valid login from the credentials file")
        return d

    @contextlib.contextmanager
    def _file_lock(self):
        fd = None
        try:
            fd = os.open(os.path.join(self.dirname, ".%s.lock" % self.base), os.O_WRONLY | os.O_CREAT, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError:
            if fd is not None:
                os.close(fd)
            fd = None
        try:
            yield
        finally:
            if fd is not None:
                os.close(fd)  # releases the lock

    def _due(self, access):
        claims = jwt_claims(access)
        exp, iat = claims.get("exp"), claims.get("iat")
        if not isinstance(exp, (int, float)) or isinstance(exp, bool):
            return False  # an opaque token: only a 401 says it is bad
        margin = REFRESH_MARGIN
        if isinstance(iat, (int, float)) and not isinstance(iat, bool) and exp > iat:
            margin = min(margin, (exp - iat) / 2)  # never refresh a token before half of its life is gone
        return exp - time.time() < margin

    def _still_good(self, access):
        exp = jwt_expiry(access)
        return exp is not None and exp - time.time() > 120

    def _current(self):
        return self.pending if self.pending is not None else self._read()

    def _locked_state(self):
        """The login to decide on, called with the locks held."""
        if self.pending is None:
            return self._read()
        try:
            on_disk = self._read()
        except CredentialError:
            on_disk = None
        if on_disk is not None and on_disk["tokens"]["refresh_token"] not in (
                self.pending_base, self.pending["tokens"]["refresh_token"]):
            self.pending = self.pending_base = None  # a newer login was installed: it wins
            return on_disk
        try:
            self._write(self.pending)
            d, self.pending, self.pending_base = self.pending, None, None
            return d
        except OSError:
            return self.pending

    def _allow_401_refresh(self):
        now = time.monotonic()
        self.refreshes = [t for t in self.refreshes if now - t < 3600]
        recent = bool(self.refreshes) and now - self.refreshes[-1] < self.SUPPRESS_401
        if recent or len(self.refreshes) >= self.MAX_401_REFRESHES:
            sys.stderr.write("credproxy %s: a 401 did not cause a refresh (one ran recently)\n" % self.route["name"])
            return False
        return True

    def credentials(self, rejected=None):
        """(access_token, account_id), refreshed first if it is due. REJECTED is a token the upstream
        just answered 401 to: refresh unless the file already holds a different one (or a refresh ran
        a moment ago)."""
        d = self._current()
        access = d["tokens"]["access_token"]
        if rejected is None and self.pending is None and not self._due(access):
            return access, d["tokens"]["account_id"]  # the fast path: nothing to do, no lock
        with self.lock, self._file_lock():
            d = self._locked_state()
            access = d["tokens"]["access_token"]
            if rejected is not None:
                need = access == rejected and self._allow_401_refresh()
            else:
                need = self._due(access) and time.monotonic() >= self.backoff_until
            if need:
                try:
                    d = self._refresh(d)
                except CredentialError:
                    if rejected is None and self._still_good(access):
                        self.backoff_until = time.monotonic() + self.BACKOFF
                    else:
                        raise
            return d["tokens"]["access_token"], d["tokens"]["account_id"]

    def _refresh(self, d):
        url = urlsplit(TOKEN_URL)
        used = d["tokens"]["refresh_token"]
        body = json.dumps({"client_id": CLIENT_ID, "grant_type": "refresh_token",
                           "refresh_reason": "proactive_expiry", "refresh_token": used}).encode()
        try:
            conn = open_connection(url.hostname, url.port or 443, read_timeout=30)
            conn.request("POST", url.path, body, {"content-type": "application/json"})
            resp = conn.getresponse()
            raw = resp.read(1 << 20)
            conn.close()
        except Exception as e:
            self._fail("the token endpoint is unreachable (%s)" % failure(e))
        try:
            new = json.loads(raw)
        except ValueError:
            new = {}
        if not isinstance(new, dict):
            new = {}
        if resp.status != 200 or not isinstance(new.get("access_token"), str) or not new["access_token"]:
            code = new.get("error")
            code = code if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,40}", code) else "-"
            if 400 <= resp.status < 500:  # most likely the token was spent by another proxy: adopt its login
                try:
                    other = self._read()
                except CredentialError:
                    other = None
                if other is not None and other["tokens"]["refresh_token"] != used:
                    sys.stderr.write("credproxy %s: adopted a login another proxy refreshed\n" % self.route["name"])
                    return other
            self._fail("the token endpoint answered %d (%s)" % (resp.status, code))
        tokens = d["tokens"]
        for k in ("access_token", "id_token", "refresh_token"):
            if isinstance(new.get(k), str) and new[k]:
                tokens[k] = new[k]
        d["last_refresh"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.refreshes.append(time.monotonic())
        try:
            self._write(d)
        except OSError as e:
            sys.stderr.write("credproxy %s: cannot write the refreshed login (%s); keeping it in memory\n"
                             % (self.route["name"], failure(e)))
            self.pending, self.pending_base = d, used
        exp = jwt_expiry(tokens["access_token"])
        sys.stderr.write("credproxy %s: login refreshed%s\n" % (
            self.route["name"], " (access token valid %.1f days)" % ((exp - time.time()) / (24 * 3600)) if exp else ""))
        return d

    def _write(self, d):
        fd, tmp = tempfile.mkstemp(dir=self.dirname, prefix="." + self.base + ".", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(d, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        try:  # make the rename itself durable
            dfd = os.open(self.dirname, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass

    def refresh_loop(self, interval):
        while not self.stopped.wait(interval):
            try:
                self.credentials()
            except Exception as e:  # the thread must outlive any one failure
                if not isinstance(e, CredentialError):
                    sys.stderr.write("credproxy %s: refresher error: %s\n" % (self.route["name"], failure(e)))


class ClientCredentialsStore:
    """A bearer token minted with an OAuth2 client_credentials grant: the client id and secret go in
    HTTP Basic auth, the scope in the form body. Minted on first use, minted again when less than half
    its life (at most 5 minutes) is left, and after a 401 for a token minted more than a minute ago
    (a fresh token is not the problem, and the agent must not be able to force a mint). A mint that
    fails while the token is still good serves the token and leaves the endpoint alone for a while.
    Unlike a login this route is optional: a failure is a 502 for its own requests only, and the
    proxy still starts."""

    eager = False
    BACKOFF = 60
    SUPPRESS_401 = 60

    def __init__(self, route):
        self.route = route
        self.path = route["credentials_file"]
        self.token_url = urlsplit(route["auth"]["token_url"])
        self.scope = route["auth"]["scope"]
        self.fix = route["fix"]
        self.lock = threading.Lock()
        self.token = None
        self.minted_at = 0.0
        self.expires = 0.0
        self.margin = 0.0
        self.backoff_until = 0.0
        self.stopped = threading.Event()

    def _fail(self, why):
        sys.stderr.write("credproxy %s: %s\n" % (self.route["name"], why))
        raise CredentialError("credential unavailable: run '%s'" % self.fix)

    def _client(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
            client_id, secret = d["client_id"], d["client_secret"]
            ok = all(isinstance(v, str) and v and v.isascii() and "\n" not in v and "\r" not in v
                     for v in (client_id, secret))
        except (OSError, ValueError, KeyError, TypeError):
            ok = False
        if not ok:
            self._fail("cannot read a valid client id and secret from the credentials file")
        return client_id, secret

    def _mint(self):
        client_id, secret = self._client()
        body = urlencode({"grant_type": "client_credentials", "scope": self.scope}).encode()
        basic = base64.b64encode(("%s:%s" % (client_id, secret)).encode()).decode()
        try:
            conn = open_connection(self.token_url.hostname, self.token_url.port or 443, read_timeout=30)
            conn.request("POST", self.token_url.path or "/", body,
                         {"Authorization": "Basic " + basic, "Content-Type": "application/x-www-form-urlencoded",
                          "Accept": "application/json", "Host": self.token_url.netloc})
            resp = conn.getresponse()
            raw = resp.read(1 << 20)
            conn.close()
        except Exception as e:
            self._fail("the token endpoint is unreachable (%s)" % failure(e))
        try:
            new = json.loads(raw)
        except ValueError:
            new = {}
        new = new if isinstance(new, dict) else {}
        token = new.get("access_token")
        if resp.status != 200 or not isinstance(token, str) or not token:
            code = new.get("error")
            code = code if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,40}", code) else "-"
            self._fail("the token endpoint answered %d (%s)" % (resp.status, code))
        life = new.get("expires_in")
        if not isinstance(life, (int, float)) or isinstance(life, bool) or life <= 0:
            life = MINT_DEFAULT_LIFETIME
        now = time.time()
        self.token, self.minted_at, self.expires = token, now, now + life
        self.margin = min(300.0, life / 2)
        sys.stderr.write("credproxy %s: token minted (valid %d s)\n" % (self.route["name"], life))

    def headers(self, rejected=None):
        with self.lock:
            now = time.time()
            if rejected is not None and rejected == self.token and now - self.minted_at >= self.SUPPRESS_401:
                self.token = None
            if self.token is None or (self.expires - now < self.margin and time.monotonic() >= self.backoff_until):
                try:
                    self._mint()
                except CredentialError:
                    if self.token is None or self.expires <= now:
                        raise
                    self.backoff_until = time.monotonic() + self.BACKOFF  # still good: serve it
            return {"Authorization": "Bearer " + self.token}, self.token


def path_allowed(target, allow):
    """The request target is an origin-form path inside ALLOW (a prefix ending in '/', an exact path, or a
    list of them), with no way out of it. It is
    checked as the exact string that is forwarded: printable ASCII only, no fragment, parameter
    or backslash, no double-encoding, and no dot segment before or after percent-decoding."""
    if not target.startswith("/") or target.startswith("//"):
        return False
    if not re.fullmatch(r"[\x21-\x7e]+", target) or any(c in target for c in "#;\\"):
        return False
    if "%25" in target.lower():
        return False
    decoded = unquote(target)
    if re.search(r"[\x00-\x1f\x7f]", decoded) or "\\" in decoded:
        return False
    path = target.split("?", 1)[0]
    if "//" in unquote(path) or {".", ".."} & set(re.split(r"[/?&=]", decoded)):
        return False
    return any(path.startswith(a) if a.endswith("/") else path == a
               for a in ([allow] if isinstance(allow, str) else allow))


class Metering:
    """This process's token counters, shared by every route that carries usage."""

    def __init__(self, store):
        self.counters = store
        self.lock = threading.Lock()
        self.unparsed_logged_at = None
        self._flight = threading.Condition()  # guards the two below
        self._in_flight = 0
        self._closed = False

    def begin(self):
        """One counted response starts; False once the process is stopping (it is not counted)."""
        with self._flight:
            if self._closed:
                return False
            self._in_flight += 1
            return True

    def end(self, count):
        """One counted response that began is over: COUNT() adds its counts, unless the process
        stopped waiting for it (it was counted as incomplete then)."""
        with self._flight:
            try:
                if not self._closed:
                    count()
            finally:
                self._in_flight -= 1
                self._flight.notify_all()

    def in_flight(self):
        with self._flight:
            return self._in_flight

    def drain(self, timeout):
        """Wait up to TIMEOUT seconds for the counted responses in flight to end, then stop
        counting; the number still in flight."""
        with self._flight:  # wait_for releases the lock while it waits
            self._flight.wait_for(lambda: self._in_flight == 0, timeout)
            self._closed = True
            return self._in_flight

    def unparsed(self, name):
        """One response could not be measured: count it, and say so at most once a minute."""
        self.counters.add_unparsed()
        now = time.monotonic()
        with self.lock:
            if self.unparsed_logged_at is not None and now - self.unparsed_logged_at < UNPARSED_LOG_EVERY:
                return
            self.unparsed_logged_at = now
        sys.stderr.write("credproxy %s: a response could not be measured\n" % name)
        sys.stderr.flush()


class ResponseMeter:
    """Measures one relayed response: its bytes go to a UsageTap (a gzip body is inflated first;
    another content-encoding cannot be read). Never raises from feed."""

    def __init__(self, fmt, resp, report_cost=False):
        self.fmt = fmt
        self.report_cost = report_cost
        self.tap = usage_tap.UsageTap(fmt, resp.getheader("content-type") or "")
        self.inflater = None
        self.off = False
        enc = (resp.getheader("content-encoding") or "").strip().lower()
        if enc == "gzip":
            self.inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif enc not in ("", "identity"):
            self.tap.unparsed = True
            self.off = True

    def feed(self, chunk):
        if self.off:
            return
        try:
            if self.inflater is None:
                self.tap.feed(chunk)
                return
            data = chunk
            while data:  # bounded pieces: a small compressed chunk can inflate to a lot
                self.tap.feed(self.inflater.decompress(data, 1 << 20))
                data = self.inflater.unconsumed_tail
        except Exception:
            self.off = True
            self.tap.unparsed = True

    def finish(self, complete, metering, name):
        try:
            measured = self.tap.result(complete)
        except Exception:
            measured = None
            self.tap.unparsed = True
        if measured is not None:
            metering.counters.add(measured, self.fmt, self.report_cost)
        elif self.tap.unparsed:
            metering.unparsed(name)
        elif not complete:  # cut off before any usage was seen (hang-up, upstream cut)
            metering.counters.add_incomplete()


def make_handler(route, idle_timeout, store=None, metering=None):
    allow = route["path_allow"]
    prefix = route.get("upstream_prefix", "")
    auth = route["auth"]
    usage = route.get("usage") if metering is not None else None

    class Handler(BaseHTTPRequestHandler):
        timeout = idle_timeout

        def log_message(self, *a):
            pass

        def reply(self, status, obj):
            body = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.send_header("connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True
            return status

        def read_body(self):
            """The request body, or ValueError (malformed or truncated) / OverflowError (too big)."""
            chunked = "chunked" in (self.headers.get("transfer-encoding") or "").lower()
            length = self.headers.get("content-length")
            if chunked and length is not None:
                raise ValueError("both transfer-encoding and content-length")
            if chunked:
                parts, total = [], 0
                while True:
                    line = self.rfile.readline(64)
                    size_text = line.split(b";")[0].strip()
                    if not line.endswith(b"\n") or not CHUNK_SIZE.fullmatch(size_text):
                        raise ValueError("bad chunk size")
                    size = int(size_text, 16)
                    if size == 0:
                        for _ in range(100):  # trailers
                            if self.rfile.readline(8192) in (b"\r\n", b"\n"):
                                return b"".join(parts)
                        raise ValueError("too many trailers")
                    total += size
                    if total > MAX_BODY:
                        raise OverflowError
                    data = self.rfile.read(size)
                    if len(data) != size or self.rfile.readline(8) not in (b"\r\n", b"\n"):
                        raise ValueError("truncated chunk")
                    parts.append(data)
            if length is None:
                return b""
            if not CONTENT_LENGTH.fullmatch(length):
                raise ValueError("bad content-length")
            n = int(length)
            if n > MAX_BODY:
                raise OverflowError
            data = self.rfile.read(n) if n else b""
            if len(data) != n:
                raise ValueError("truncated body")
            return data

        def connect(self):
            host, _, port = route["upstream_host"].partition(":")
            return open_connection(host, int(port) if port else None)

        def credential_headers(self, rejected=None):
            """The headers that carry the credential, and the token they carry (for a 401 retry)."""
            if store is not None:
                return store.headers(rejected)
            secret = read_secret(route)
            if auth["header"] == "x-api-key":
                return {"x-api-key": secret}, secret
            return {"Authorization": "Bearer " + secret}, secret

        def forward(self, body, extra):
            conn = self.connect()
            try:
                conn.request(self.command, prefix + self.path, body or None,
                             {**self.clean, **extra, "Host": route["upstream_host"]})
                return conn, conn.getresponse()
            except BaseException:
                conn.close()
                raise

        def handle_any(self):
            started = time.monotonic()
            status = "-"
            try:
                if self.command == "GET" and self.path == HEALTH:
                    status = self.reply(200, {"ok": True})
                    return
                if not path_allowed(self.path, allow):
                    status = self.reply(403, {"error": "path not allowed"})
                    return
                try:
                    body = self.read_body()
                except OverflowError:
                    status = self.reply(413, {"error": "request too large"})
                    return
                except (ValueError, OSError):
                    status = self.reply(400, {"error": "bad request"})
                    return
                self.clean = {k: v for k, v in self.headers.items() if k.lower() not in HOP | STRIP}
                counted = (usage is not None and self.command == "POST"
                           and self.path.split("?", 1)[0] == usage["path"])
                if counted:  # an uncompressed response, so the tap can read it
                    self.clean = {k: v for k, v in self.clean.items() if k.lower() != "accept-encoding"}
                    self.clean["Accept-Encoding"] = "identity"
                try:
                    extra, used = self.credential_headers()
                except CredentialError as e:
                    status = self.reply(502, {"error": str(e)})
                    return
                try:
                    conn, resp = self.forward(body, extra)
                    if resp.status == 401 and store is not None:
                        resp.read()
                        conn.close()
                        extra, _ = self.credential_headers(rejected=used)
                        conn, resp = self.forward(body, extra)
                except CredentialError as e:
                    status = self.reply(502, {"error": str(e)})
                    return
                except Exception as e:
                    sys.stderr.write("credproxy %s: upstream failure: %s\n" % (route["name"], failure(e)))
                    status = self.reply(502, {"error": "upstream unreachable"})
                    return
                status = resp.status
                self.send_response(resp.status)
                for k, v in resp.getheaders():
                    if k.lower() not in HOP:
                        self.send_header(k, v)
                self.send_header("connection", "close")
                self.end_headers()
                meter = None
                if counted and 200 <= resp.status < 300:
                    try:
                        meter = ResponseMeter(usage["format"], resp, usage.get("report_cost", False))
                    except Exception:
                        meter = None
                    if meter is not None and not metering.begin():
                        meter = None
                ended = False
                try:
                    while True:
                        chunk = resp.read1(65536)
                        if not chunk:
                            break
                        if meter is not None:
                            try:
                                meter.feed(chunk)
                            except Exception:
                                pass
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    ended = True
                except (OSError, http.client.HTTPException):
                    pass
                finally:
                    conn.close()
                    if meter is not None:
                        def count():
                            # Judged on the upstream read alone: a client that hangs up after the
                            # whole usage was read leaves a complete response. A body with a length
                            # that ended short was cut off, not finished.
                            left = getattr(resp, "length", None)
                            complete = ((ended and not (isinstance(left, int) and left > 0))
                                        or left == 0 or meter.tap.final)
                            meter.finish(complete, metering, route["name"])
                        try:
                            metering.end(count)
                        except Exception:
                            pass
                self.close_connection = True
            finally:
                log(route, self.command, self.path, status, started)

        do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = handle_any

    return Handler


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, slots, store=None, metering=None):
        # As many connections may wait to be accepted as may be served at once: the default
        # backlog (5) overflows when the agent's subagents send a burst, and a kernel that
        # aborts on overflow resets them.
        self.request_queue_size = slots.max
        super().__init__(addr, handler)
        self.slots = slots
        self.store = store
        self.metering = metering
        self._stopping = False
        self._wake_r, self._wake_w = os.pipe()
        self._served = threading.Event()
        self._served.set()

    def serve_forever(self, poll_interval=None):
        """Serve until shutdown(), which wakes the loop at once: it waits on no poll interval."""
        self._served.clear()
        try:
            with selectors.DefaultSelector() as sel:
                sel.register(self, selectors.EVENT_READ)
                sel.register(self._wake_r, selectors.EVENT_READ)
                while not self._stopping:
                    if any(key.fileobj is self for key, _ in sel.select()):
                        self._handle_request_noblock()
                    self.service_actions()
        finally:
            self._served.set()

    def shutdown(self):
        """Stop serve_forever and wait for it to return. Idempotent."""
        if not self._stopping:
            self._stopping = True
            os.write(self._wake_w, b"\0")
        self._served.wait()

    def server_close(self):
        super().server_close()
        for fd in (self._wake_r, self._wake_w):
            try:
                os.close(fd)
            except OSError:
                pass
        self._wake_r = self._wake_w = -1

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.0 503 Service Unavailable\r\ncontent-length: 0\r\nconnection: close\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def open_metering(routes, directory):
    """The process's Metering for the routes that carry usage, or None (no such route, or the
    counters directory cannot be written and no route requires it: logged)."""
    counted = [r for r in routes if "usage" in r]
    if not counted:
        return None
    store = counters.Counters(directory)
    try:
        store.probe()
    except OSError:
        if any(r["usage"]["require_counters"] for r in counted):
            raise RouteError("the counters directory %s cannot be written (a cost budget needs the token "
                             "counts): mount it read-write" % directory) from None
        sys.stderr.write("credproxy: counters not writable, not counting\n")
        sys.stderr.flush()
        return None
    return Metering(store)


class Slots(threading.BoundedSemaphore):
    """The requests every route together serves at once."""

    def __init__(self, n):
        super().__init__(n)
        self.max = n


def serve(routes, ready=None, idle_timeout=30, max_threads=MAX_UPSTREAMS, refresh_every=600, counters_dir=None):
    """Bind every route on loopback and serve in background threads; returns the servers. The
    routes share MAX_THREADS request slots; a request past them is a 503. A login
    that cannot be used raises CredentialError, and a counters directory a route requires but cannot
    be written raises RouteError, before anything is served or reported ready. Each oauth route's
    login is also checked every REFRESH_EVERY seconds, so a token is renewed before a request needs
    it. COUNTERS_DIR defaults to env CREDPROXY_COUNTERS_DIR, else /var/lib/nsight-counters."""
    routes = [check_route(r) for r in routes]
    if counters_dir is None:
        counters_dir = os.environ.get("CREDPROXY_COUNTERS_DIR") or COUNTERS_DIR
    metering = open_metering(routes, counters_dir)
    servers, slots = [], Slots(max_threads)
    try:
        for r in routes:
            kind = r["auth"].get("kind")
            store = LoginStore(r) if kind == "oauth" else ClientCredentialsStore(r) if kind == "client_credentials" else None
            m = metering if "usage" in r else None
            servers.append(Server(("127.0.0.1", r["listen"]), make_handler(r, idle_timeout, store, m),
                                  slots, store, m))
    except OSError:
        for s in servers:
            s.server_close()
        raise
    try:
        for s in servers:  # a login that cannot be used stops the proxy: the pod never reports ready
            if s.store is not None and s.store.eager:
                s.store.credentials()
    except CredentialError:
        for s in servers:
            s.server_close()
        raise
    if metering is not None:
        metering.counters.start()
    for s in servers:
        threading.Thread(target=s.serve_forever, daemon=True).start()
        if s.store is not None and s.store.eager:
            threading.Thread(target=s.store.refresh_loop, args=(refresh_every,), daemon=True).start()
    if ready:
        with open(ready, "w") as f:
            f.write("ready\n")
    return servers


def stop(server):
    """Stop one server; its counters (shared by every counted route) write a last time and stop."""
    if server.store is not None:
        server.store.stopped.set()
    server.shutdown()
    server.server_close()
    if server.metering is not None:
        server.metering.counters.stop()


def sigterm_handler(servers):
    """Exit soon: wait up to DRAIN_WAIT seconds for the counted responses in flight, count each
    one still in flight as incomplete, end the counters flusher and write the token counts (a
    failure to write them still exits)."""
    metering = next((s.metering for s in servers if s.metering is not None), None)

    def handler(*a):
        try:
            if metering is not None:
                for _ in range(metering.drain(DRAIN_WAIT)):
                    metering.counters.add_incomplete()
        except Exception:
            pass
        try:
            if metering is not None:
                metering.counters.stop()
        except Exception:
            pass
        os._exit(0)
    return handler


def main(argv):
    if len(argv) != 2:
        sys.exit("usage: credproxy.py ROUTES.json")
    with open(argv[1]) as f:
        routes = json.load(f)["routes"]
    try:
        servers = serve(routes, ready=os.environ.get("CREDPROXY_READY"))
    except (CredentialError, RouteError) as e:
        sys.exit("credproxy: %s" % e)
    # The main thread only waits below, so the handler never runs while it holds a counters lock.
    signal.signal(signal.SIGTERM, sigterm_handler(servers))
    threading.Event().wait()


if __name__ == "__main__":
    main(sys.argv)
