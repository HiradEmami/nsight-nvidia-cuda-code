#!/bin/bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

set -euo pipefail

PROVIDER_ENV="/etc/nsight/provider.env"

# The session's model provider (base URL, placeholder credential, models), written by the host.
if [ -f "$PROVIDER_ENV" ]; then
    set -a
    # shellcheck disable=SC1090
    source "$PROVIDER_ENV"
    set +a
else
    echo "nsight-agent: WARNING: $PROVIDER_ENV not found — no model provider configured" >&2
fi

# What integrations give the agent (a service's URL and a placeholder token), one file each,
# written by the host: nothing here is a credential.
for f in /etc/nsight/env.d/*.env; do
    [ -f "$f" ] || continue
    set -a
    # shellcheck disable=SC1090
    source "$f"
    set +a
done

# Route agent HTTPS through the pod's tinyproxy sidecar.
export HTTPS_PROXY="${HTTPS_PROXY:-http://127.0.0.1:8118}"
# The credential proxy is on loopback: never send it through tinyproxy.
export NO_PROXY="127.0.0.1,localhost${NO_PROXY:+,$NO_PROXY}"

# Inject the session workspace path into .claude.json so Claude Code
# skips the "do you trust this folder?" dialog for this session.
if [ -f /home/nsight-user/.claude.json ]; then
    python3 - "$PWD" <<'PYEOF'
import json, sys, os
path = sys.argv[1]
claude_json = '/home/nsight-user/.claude.json'
try:
    d = json.loads(open(claude_json).read())
except Exception:
    d = {}
d.setdefault('projects', {})[path] = {
    **d.get('projects', {}).get(path, {}),
    'hasTrustDialogAccepted': True,
    'projectOnboardingSeenCount': 1,
}
# Approve the API key: Claude Code recognises a key by its last 20 characters
api_key = os.environ.get('ANTHROPIC_API_KEY', '').strip()
if api_key:
    key_id = api_key[-20:]
    approved = d.setdefault('customApiKeyResponses', {}).setdefault('approved', [])
    d['customApiKeyResponses'].setdefault('rejected', [])
    if key_id not in approved:
        approved.append(key_id)
open(claude_json, 'w').write(json.dumps(d, indent=2) + '\n')
PYEOF
fi

# A Codex session's launch starts with --codex.
if [ "${1:-}" = --codex ]; then
    shift
    exec /usr/local/libexec/nsight/codex/launch "$@"
fi
exec claude "$@"
