#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Container-level test of the credential proxy: in a real pod, the agent container (launched with
# exactly the flags `nsight` uses) can use the credential through credproxy but cannot read it.
#
# The pod has the proxy image with its real iptables rules and credproxy, a fake upstream that
# echoes the headers it receives (an extra container of the proxy image, on the pod's loopback),
# and the agent container. The credential is a synthetic value in a throwaway directory.
#
# credproxy always speaks TLS through tinyproxy. To reach the fake upstream over plain http, the
# test runs the image's own credproxy.py under a small wrapper that swaps its open_connection for
# the fakes' hosts; every other host (api.anthropic.com below) takes the real path.
#
#   harness/credproxy-test.sh
#
# Needs podman, the two images built (make build), and a host path podman can mount (the
# temp directory). The agent image needs bash, curl and python3.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE_PROXY=$("$HERE/../libexec/nsight-agent-flags" image proxy)
IMAGE_AGENT=$("$HERE/../libexec/nsight-agent-flags" image agent)
POD="nsight-credproxy-$$"
WORK="$(mktemp -d)"
SECRET="sk-REAL-CONTAINER-TEST-0123456789abcdef"
PASS=0; FAIL=0
_pass() { echo "PASS  $1"; PASS=$((PASS + 1)); }
_fail() { echo "FAIL  $1"; FAIL=$((FAIL + 1)); }
_cleanup() { podman pod rm -f "$POD" >/dev/null 2>&1; rm -rf "$WORK"; }
trap _cleanup EXIT

AGENT_FLAGS=(); POD_FLAGS=()
while IFS= read -r f; do AGENT_FLAGS+=("$f"); done < <("$HERE/../libexec/nsight-agent-flags" container) || true
while IFS= read -r f; do POD_FLAGS+=("$f"); done < <("$HERE/../libexec/nsight-agent-flags" pod) || true

mkdir -p "$WORK/credentials/claude"
chmod 700 "$WORK/credentials" "$WORK/credentials/claude"
printf '%s\n' "$SECRET" > "$WORK/credentials/claude/secret"
chmod 600 "$WORK/credentials/claude/secret"
mkdir -p "$WORK/credentials/codex"
chmod 700 "$WORK/credentials/codex"
python3 - "$WORK/credentials/codex/auth.json" <<'EOF'
import base64, json, sys, time
def jwt(exp):
    b = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return "%s.%s.sig" % (b({"alg": "none"}), b({"exp": int(exp), "jti": "old"}))
json.dump({"auth_mode": "chatgpt", "tokens": {"id_token": "id.old.x", "access_token": jwt(time.time() + 3600),
           "refresh_token": "rt-container-old", "account_id": "acct-container"}, "last_refresh": "2026-11-01T00:00:00Z"},
          open(sys.argv[1], "w"))
EOF
chmod 600 "$WORK/credentials/codex/auth.json"
mkdir -p "$WORK/credentials/svc"
chmod 700 "$WORK/credentials/svc"
printf '%s' '{"client_id": "svc-id-CONTAINER", "client_secret": "svc-secret-CONTAINER-0123"}' > "$WORK/credentials/svc/account.json"
chmod 600 "$WORK/credentials/svc/account.json"
cat > "$WORK/routes.json" <<'EOF'
{"routes": [{"name": "claude", "listen": 8201, "upstream_host": "test-upstream.example", "upstream_prefix": "",
  "path_allow": "/v1/", "auth": {"header": "x-api-key"}, "secret_file": "/credentials/claude/secret"},
 {"name": "anthropic", "listen": 8202, "upstream_host": "api.anthropic.com", "upstream_prefix": "",
  "path_allow": "/v1/", "auth": {"header": "x-api-key"}, "secret_file": "/credentials/claude/secret"},
 {"name": "codex", "listen": 8203, "upstream_host": "chatgpt.com", "upstream_prefix": "",
  "path_allow": "/backend-api/codex/", "auth": {"kind": "oauth"},
  "credentials_file": "/credentials/codex/auth.json"},
 {"name": "svc", "listen": 8204, "upstream_host": "svc-test.example", "upstream_prefix": "",
  "path_allow": "/api/v1/", "auth": {"kind": "client_credentials", "token_url": "https://tok-test.example/tok/token",
  "scope": "research"}, "credentials_file": "/credentials/svc/account.json", "fix": "nsight configure svc"}]}
EOF
cat > "$WORK/upstream.py" <<'EOF'
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        self.rfile.read(int(self.headers.get("content-length") or 0))
        body = json.dumps({k.lower(): v for k, v in self.headers.items()}).encode()
        self.send_response(200); self.send_header("content-length", str(len(body))); self.end_headers(); self.wfile.write(body)
import base64, threading, time
class T(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        form = self.rfile.read(int(self.headers.get("content-length") or 0)).decode()
        if self.path == "/tok/token":  # a service account
            want = "Basic " + base64.b64encode(b"svc-id-CONTAINER:svc-secret-CONTAINER-0123").decode()
            ok = self.headers.get("authorization") == want and form == "grant_type=client_credentials&scope=research"
            body = json.dumps({"access_token": "svc-minted-token", "expires_in": 3600} if ok else {"error": "invalid_client"}).encode()
            self.send_response(200 if ok else 401); self.send_header("content-length", str(len(body))); self.end_headers(); self.wfile.write(body)
            return
        b = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
        body = json.dumps({"access_token": "%s.%s.sig" % (b({"alg": "none"}), b({"exp": int(time.time()) + 864000, "jti": "new"})),
                           "refresh_token": "rt-container-new", "id_token": "id.new.x"}).encode()
        self.send_response(200); self.send_header("content-length", str(len(body))); self.end_headers(); self.wfile.write(body)
threading.Thread(target=HTTPServer(("127.0.0.1", 9001), T).serve_forever, daemon=True).start()
HTTPServer(("127.0.0.1", 9000), H).serve_forever()
EOF

cat > "$WORK/credproxy.py" <<'EOF'
import http.client, importlib.util, sys
spec = importlib.util.spec_from_file_location("credproxy_real", "/opt/credproxy/credproxy_real.py")
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)
FAKES = {"test-upstream.example": 9000, "chatgpt.com": 9000, "auth.openai.com": 9001,
         "svc-test.example": 9000, "tok-test.example": 9001}
real_open = c.open_connection
def open_connection(host, port, connect_timeout=15, read_timeout=600):
    if host not in FAKES:
        return real_open(host, port, connect_timeout, read_timeout)
    conn = http.client.HTTPConnection("127.0.0.1", FAKES[host], timeout=connect_timeout)
    conn.connect()
    conn.sock.settimeout(read_timeout)
    return conn
c.open_connection = open_connection
c.main(sys.argv)
EOF
# The image's own credproxy.py, which the wrapper loads.
podman run --rm --entrypoint cat "$IMAGE_PROXY" /opt/credproxy/credproxy.py > "$WORK/credproxy_real.py" \
    || { echo "cannot read credproxy.py from the proxy image"; exit 1; }

printf '%s\n' '^api\.anthropic\.com$' > "$WORK/allowlist.derived"   # what `nsight-provider prepare` writes
podman pod create --name "$POD" "${POD_FLAGS[@]}" >/dev/null \
    || { echo "cannot create pod"; exit 1; }
# The fake token endpoint first: credproxy refreshes a login that is due before it reports ready.
podman run -d --pod "$POD" --name "$POD-upstream" -v "$WORK/upstream.py:/upstream.py:ro" \
    --entrypoint python3 "$IMAGE_PROXY" /upstream.py >/dev/null || { echo "cannot start fake upstream"; exit 1; }
podman run -d --pod "$POD" --name "$POD-proxy" --user 0:0 --cap-add NET_ADMIN \
    -v "$WORK/credproxy.py:/opt/credproxy/credproxy.py:ro" \
    -v "$WORK/credproxy_real.py:/opt/credproxy/credproxy_real.py:ro" \
    -v "$WORK/routes.json:/etc/credproxy/routes.json:ro" \
    -v "$WORK/allowlist.derived:/etc/tinyproxy/allowlist.derived:ro" \
    -v "$WORK/credentials/claude:/credentials/claude:ro" \
    -v "$WORK/credentials/codex:/credentials/codex:rw" \
    -v "$WORK/credentials/svc:/credentials/svc:ro" \
    "$IMAGE_PROXY" >/dev/null || { echo "cannot start proxy"; exit 1; }
for _ in $(seq 1 50); do
    podman exec "$POD-proxy" test -f /run/credproxy/ready 2>/dev/null && break
    sleep 0.2
done

agent() {   # agent <shell command>: run it in the agent container, print its output
    podman run --rm --pod "$POD" "${AGENT_FLAGS[@]}" --entrypoint bash "$IMAGE_AGENT" -c "$1" 2>&1
}
code() { agent "curl -s -o /dev/null -w %{http_code} --max-time 8 $1"; }

# 1. credproxy is up and the agent reaches it on loopback.
[ "$(code http://127.0.0.1:8201/_credproxy/health)" = "200" ] \
    && _pass "agent reaches credproxy on 127.0.0.1:8201" || _fail "agent cannot reach credproxy"

# 2. The request reaches the upstream with the real credential in place of the placeholder.
echoed=$(agent "curl -s --max-time 8 -H 'x-api-key: PLACEHOLDER-KEY-0123456789' -H 'authorization: Bearer PLACEHOLDER' \
    -d '{}' http://127.0.0.1:8201/v1/messages")
python3 - "$SECRET" "$echoed" <<'EOF' && _pass "upstream got the real key; the agent's own auth headers were dropped" \
    || _fail "upstream headers wrong"
import json, sys
secret, body = sys.argv[1:]
h = json.loads(body)
assert h.get("x-api-key") == secret, "x-api-key not injected"
assert "authorization" not in h, "agent's authorization header reached upstream"
EOF

# 3. Paths outside the route's allowlist are refused.
[ "$(code "-d {} http://127.0.0.1:8201/other")" = "403" ] \
    && _pass "a path outside path_allow is refused (403)" || _fail "path outside path_allow not refused"

# 4. The agent cannot read the secret: nothing in its processes' environment or command lines.
# The pattern matches the secret without containing it, so this grep's own command line is no hit.
PATTERN="${SECRET%?}[${SECRET: -1}]"
leak=$(agent "grep -l '$PATTERN' /proc/*/environ /proc/*/cmdline 2>/dev/null | head -3")
[ -z "$leak" ] && _pass "the secret is in no process environment or command line the agent can see" \
    || _fail "secret visible in the agent's /proc: $leak"
agent 'env' | grep -q "$SECRET" && _fail "secret in the agent's environment" \
    || _pass "the secret is not in the agent's environment"

# 5. The PID namespace is not shared: the agent sees neither credproxy nor tinyproxy.
procs=$(agent 'for p in /proc/[0-9]*; do tr "\0" " " < $p/cmdline 2>/dev/null; echo; done')
if echo "$procs" | grep -qE "credproxy|tinyproxy"; then
    _fail "the agent can see the proxy container's processes (PID namespace shared)"
else
    _pass "the agent cannot see the proxy container's processes"
fi

# 6. Direct egress is still blocked for the agent.
direct=$(agent 'curl -s -o /dev/null -w %{http_code} --max-time 8 --noproxy "*" https://example.com')
[[ "$direct" =~ ^[2345][0-9][0-9]$ ]] && _fail "direct egress worked ($direct)" || _pass "direct egress from the agent is blocked"

# 7. credproxy runs as uid 1001 with no capability.
status=$(podman exec "$POD-proxy" sh -c 'for p in /proc/[0-9]*; do
    if tr "\0" " " < $p/cmdline 2>/dev/null | grep -q "credproxy.py"; then cat $p/status; break; fi; done')
uid=$(echo "$status" | awk '/^Uid:/{print $2}'); caps=$(echo "$status" | awk '/^CapEff:/{print $2}')
[ "$uid" = "1001" ] && _pass "credproxy runs as uid 1001" || _fail "credproxy uid is '$uid'"
[ "$caps" = "0000000000000000" ] && _pass "credproxy has no effective capabilities" || _fail "credproxy CapEff=$caps"

# 7b. credproxy cannot regain privileges: no-new-privs, an empty bounding set.
nnp=$(echo "$status" | awk '/^NoNewPrivs:/{print $2}'); bnd=$(echo "$status" | awk '/^CapBnd:/{print $2}')
[ "$nnp" = "1" ] && [ "$bnd" = "0000000000000000" ] \
    && _pass "credproxy has no-new-privs and an empty bounding set" || _fail "credproxy NoNewPrivs=$nnp CapBnd=$bnd"

# 7c. The proxy image trusts the public CAs (without them every real upstream call is a 502).
podman exec "$POD-proxy" python3 -c "import ssl, sys; sys.exit(0 if ssl.create_default_context().cert_store_stats()['x509_ca'] > 0 else 1)" \
    && _pass "the proxy image has a CA bundle" || _fail "the proxy image has no CA bundle"

# 7d. The real path: agent -> credproxy -> CONNECT through tinyproxy -> TLS to api.anthropic.com. The
# key is a synthetic value, so a working path answers 401 (authentication_error) from Anthropic itself.
live=$(agent 'curl -s -o /dev/null -w %{http_code} --max-time 20 -H "x-api-key: PLACEHOLDER" http://127.0.0.1:8202/v1/models')
[ "$live" = "401" ] && _pass "credproxy reaches api.anthropic.com over TLS through tinyproxy (401 for a synthetic key)" \
    || _fail "live upstream check returned '$live' (expected 401; needs network)"

# 7e. A ChatGPT login: the proxy refreshes the near-expiry token, injects the new one with the account id,
# and rewrites the login file on the host by rename inside the bind-mounted directory.
login_echo=$(agent "curl -s --max-time 10 -H 'authorization: Bearer PLACEHOLDER-LOGIN' -H 'chatgpt-account-id: agent-says' \
    -d '{}' http://127.0.0.1:8203/backend-api/codex/responses")
python3 - "$login_echo" "$WORK/credentials/codex/auth.json" <<'EOF' && _pass "the proxy refreshed the login, injected the new token and account id, and rewrote the file on the host" \
    || _fail "oauth refresh path wrong"
import json, os, stat, sys
echo, path = json.loads(sys.argv[1]), sys.argv[2]
stored = json.load(open(path))["tokens"]
assert stored["refresh_token"] == "rt-container-new", "refresh token not rotated on the host"
assert echo["authorization"] == "Bearer " + stored["access_token"], "upstream did not get the refreshed access token"
assert echo["chatgpt-account-id"] == "acct-container", "account id wrong"
assert stat.S_IMODE(os.stat(path).st_mode) == 0o600, "login file mode changed"
assert not [n for n in os.listdir(os.path.dirname(path)) if n.endswith(".tmp")], "temp file left behind"
EOF
leak=$(agent "grep -l 'rt-container-ol[d]\|rt-container-ne[w]\|acct-containe[r]' /proc/*/environ /proc/*/cmdline 2>/dev/null | head -3")
out=$(agent 'ls /credentials 2>&1; env')
if [ -z "$leak" ] && ! echo "$out" | grep -q "rt-container\|auth.json"; then
    _pass "the agent can see no part of the login"
else
    _fail "the agent can see the login: $leak $out"
fi

# 7f. service-account: the proxy mints the token with the service account (Basic auth, client_credentials)
# and injects it in place of the agent's placeholder; the agent sees no part of the account.
svc_echo=$(agent "curl -s --max-time 10 -H 'authorization: Bearer PLACEHOLDER-SVC-TOKEN' -d '{}' http://127.0.0.1:8204/api/v1/version")
python3 - "$svc_echo" <<'EOF2' && _pass "the proxy minted the service-account token and injected it for the agent's placeholder" \
    || _fail "service-account route wrong: $svc_echo"
import json, sys
echo = json.loads(sys.argv[1])
assert echo["authorization"] == "Bearer svc-minted-token", echo
EOF2
svc_leak=$(agent "grep -l 'svc-id-CONTAINE[R]\|svc-secret-CONTAINER-012[3]\|svc-minted-toke[n]' /proc/*/environ /proc/*/cmdline 2>/dev/null | head -3")
svc_out=$(agent 'ls /credentials 2>&1; env')
if [ -z "$svc_leak" ] && ! echo "$svc_out" | grep -q "svc-secret-CONTAINER\|svc-minted\|account.json"; then
    _pass "the agent can see no part of the service account"
else
    _fail "the agent can see the service account: $svc_leak $svc_out"
fi

# 8. The proxy container stops if credproxy dies.
podman exec "$POD-proxy" sh -c 'for p in /proc/[0-9]*; do
    if tr "\0" " " < $p/cmdline 2>/dev/null | grep -q "credproxy.py"; then kill ${p#/proc/}; fi; done'
for _ in $(seq 1 15); do
    [ "$(podman inspect -f '{{.State.Running}}' "$POD-proxy" 2>/dev/null)" = "false" ] && break
    sleep 1
done
[ "$(podman inspect -f '{{.State.Running}}' "$POD-proxy" 2>/dev/null)" = "false" ] \
    && _pass "the proxy container exits when credproxy dies" || _fail "the proxy container kept running"

echo
echo "$PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
