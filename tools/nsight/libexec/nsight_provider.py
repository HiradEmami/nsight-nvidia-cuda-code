# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Model providers for Nsight agents: presets, the operator's selection and credential, and
the environment an agent gets from them.

The agent (Claude Code or Codex) calls a language model, and the operator chooses which service
answers: Anthropic or OpenAI directly, or a gateway of their own. This module is the host's side
of that choice. It never holds the agent's keys in the agent: it writes what the agent needs to
reach the provider (a base URL on the credential proxy, a placeholder key, model names) and what
the proxy needs to forward the call (the real credential, the route, the allowed hosts).

Presets installed with Nsight AI Agent:

  libexec/providers/<agent>/<name>.toml   shipped presets (next to this module)
  integrations/<n>/...                    presets an integration contributes (`provider.presets.<agent>`)

Under NSIGHT_HOME (default ~/.nsight):

  presets/<agent>/<name>.toml             operator presets; override a shipped one by name
  provider/<agent>.toml                  selection: preset, credential kind, optional overrides
  credentials/<agent>/secret              the credential (directory 0700, file 0600)

Every name read from a file or a selection is checked against NAME_RE before it is used to
build a path, so a selection cannot make this module open anything outside those directories.

Stdlib only.
"""
import json
import math
import os
import re
import shlex
import subprocess
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit

import nsight_credential

AGENTS = ("claude", "codex")
CREDENTIAL_KINDS = ("api-key", "setup-token", "login")
LOGIN_AGENTS = ("codex",)  # agents whose login the proxy can refresh
LOGIN_TOKEN_HOSTS = {"codex": "auth.openai.com"}  # where each agent's login is refreshed (credproxy's TOKEN_URL)
NAME_RE = re.compile(r"[a-z][a-z0-9-]{1,31}")
_KEY_HEADERS = ("x-api-key", "bearer")
_MODEL_TIERS = ("opus", "sonnet", "haiku")
_HOSTNAME = re.compile(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?")
# The token counts credproxy keeps per response format: a copy of usage_tap.BUCKETS (the proxy
# image's module; a test compares the two). Prices are USD per million tokens of one bucket.
BUCKETS = {
    "anthropic": ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h"),
    "openai": ("input", "cache_read", "cache_write", "output"),
}
USAGE_FORMAT = {"claude": "anthropic", "codex": "openai"}  # the response format each agent's calls use
_PRICE_GLOB = re.compile(r"[A-Za-z0-9._:/@*+-]{1,80}")
MAX_PRICE_ENTRIES = 200
MAX_PRICE = 10000


class ProviderError(Exception):
    """A configuration problem the operator can fix; the message says how."""


@dataclass(frozen=True)
class Preset:
    agent: str
    name: str
    upstream: str
    path: str
    credentials: tuple
    key_header: str
    env: dict = field(default_factory=dict)
    models: dict = field(default_factory=dict)
    model: str = ""
    prices: dict = field(default_factory=dict)  # {} (unpriced) or {"as_of", "source", "models": {glob: {bucket: float}}}
    cost: str = ""  # "reported": the provider's responses carry their own cost (then prices is {}); else ""


def _check_name(kind, value):
    if not isinstance(value, str) or not NAME_RE.fullmatch(value):
        raise ProviderError("invalid %s name %r (lowercase letters, digits and '-', 2-32 characters)"
                             % (kind, value))
    return value


def _check_agent(agent):
    if agent not in AGENTS:
        raise ProviderError("unknown agent %r (one of: %s)" % (agent, ", ".join(AGENTS)))
    return agent


def shipped_dir(libexec=None):
    base = Path(libexec) if libexec is not None else Path(__file__).resolve().parent
    return base / "providers"


def _check_upstream(f, upstream):
    """https://host[:port][/prefix], normalised (lower-case host). Stricter than a URL parser:
    the credential proxy refuses a route it dislikes and the pod would then fail to start."""
    if not isinstance(upstream, str):
        raise ProviderError("%s: upstream must be a string" % f)
    bad = ProviderError("%s: upstream must be https://host[:port][/prefix], got %r" % (f, upstream))
    u = urlsplit(upstream)
    try:
        port = u.port
    except ValueError:
        raise bad from None
    host = (u.hostname or "")
    if (u.scheme != "https" or u.username is not None or u.password is not None or u.query or u.fragment
            or not _HOSTNAME.fullmatch(host) or ".." in host
            or (port is not None and not 0 < port < 65536)
            or not re.fullmatch(r"(/[A-Za-z0-9._~-]+)*/?", u.path)):
        raise bad
    if port not in (None, 443):  # the egress proxy (tinyproxy ConnectPort) connects to 443 only
        raise ProviderError("%s: upstream port must be 443 (the egress proxy connects to no other), got %d"
                             % (f, port))
    return "https://" + host + (":%d" % port if port is not None else "") + u.path.rstrip("/")


def _str_map(f, key, value):
    if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                               for k, v in value.items()):
        raise ProviderError("%s: [%s] must map strings to strings" % (f, key))
    return dict(value)


_PRESET_KEYS = {"name", "upstream", "path", "credentials", "key_header", "model", "models", "env",
                "prices", "cost"}
_SELECTION_KEYS = {"preset", "credential", "upstream", "path", "model", "models", "env", "prices", "cost"}
_UNUSED_FIELDS = {"claude": ("path", "model"), "codex": ("models",)}


def _price_text(f, key, value):
    if not isinstance(value, str) or not value or len(value) > 200 or not value.isprintable():
        raise ProviderError("%s: [prices] %s must be a quoted, printable string of 1-200 characters" % (f, key))
    return value


def _check_prices(f, agent, value, partial=False):
    """The validated [prices] table: {"as_of", "source", "models": {glob: {bucket: float}}}, prices
    in USD per million tokens. PARTIAL (a selection's overrides): each key is optional."""
    keys = {"as_of", "source", "models"}
    if not isinstance(value, dict):
        raise ProviderError('%s: prices must be a table: [prices] with as_of, source and [prices.models."<model glob>"]'
                            % f)
    if set(value) - keys:
        raise ProviderError("%s: [prices] takes as_of, source and models only, not: %s"
                            % (f, ", ".join(sorted(set(value) - keys))))
    if not partial and set(value) != keys:
        raise ProviderError('%s: [prices] needs as_of, source and at least one [prices.models."<model glob>"]' % f)
    out = {k: _price_text(f, k, value[k]) for k in ("as_of", "source") if k in value}
    if "models" in value:
        models = value["models"]
        if not isinstance(models, dict) or not models:
            raise ProviderError('%s: [prices.models] must hold [prices.models."<model glob>"] tables' % f)
        if len(models) > MAX_PRICE_ENTRIES:
            raise ProviderError("%s: [prices.models] has %d entries; at most %d"
                                % (f, len(models), MAX_PRICE_ENTRIES))
        buckets = BUCKETS[USAGE_FORMAT[agent]]
        out["models"] = {}
        for glob, entry in models.items():
            if not _PRICE_GLOB.fullmatch(glob):
                raise ProviderError("%s: [prices.models] key %r must be a model name or glob of 1-80 "
                                    "letters, digits and ._:/@*+-" % (f, glob))
            where = '[prices.models."%s"]' % glob
            if not isinstance(entry, dict) or not entry:
                raise ProviderError("%s: %s must be a table of prices by token kind (%s)"
                                    % (f, where, ", ".join(buckets)))
            if set(entry) - set(buckets):
                raise ProviderError("%s: %s: unknown token kind(s) %s for %s; use: %s"
                                    % (f, where, ", ".join(sorted(set(entry) - set(buckets))), agent,
                                       ", ".join(buckets)))
            for bucket, price in entry.items():
                if (isinstance(price, bool) or not isinstance(price, (int, float))
                        or (isinstance(price, float) and not math.isfinite(price))
                        or not 0 <= price <= MAX_PRICE):
                    raise ProviderError("%s: %s %s must be a number from 0 to %d (USD per million tokens), got %r"
                                        % (f, where, bucket, MAX_PRICE, price))
            out["models"][glob] = {b: float(v) for b, v in entry.items()}
    return out


def _check_fields(f, agent, d, partial=False):
    """The validated values of the fields a preset and a selection file share (each only if
    present in D): path, model, [env], [models], [prices] (PARTIAL: a selection's). Selection
    overrides go through the same rules as preset fields, because they reach the agent's
    environment file and Codex's flags."""
    out = {}
    for key in _UNUSED_FIELDS[agent]:
        if key in d:
            raise ProviderError("%s: %s is not used by %s" % (f, key, agent))
    if "path" in d:
        if not isinstance(d["path"], str) or (d["path"] and not re.fullmatch(r"(/[A-Za-z0-9._~-]+)+", d["path"])):
            raise ProviderError("%s: path must be empty or /segment[/segment] with no trailing '/'" % f)
        out["path"] = d["path"]
    if "model" in d:
        if not isinstance(d["model"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]*", d["model"]):
            raise ProviderError("%s: model must be a plain model name (letters, digits and ._:/@+-)" % f)
        out["model"] = d["model"]
    if "models" in d:
        out["models"] = _str_map(f, "models", d["models"])
        if set(out["models"]) - set(_MODEL_TIERS):
            raise ProviderError("%s: [models] keys must be among: %s" % (f, ", ".join(_MODEL_TIERS)))
    if "env" in d:
        out["env"] = _str_map(f, "env", d["env"])
        if any(not re.fullmatch(r"[A-Z][A-Z0-9_]*", k) for k in out["env"]):
            raise ProviderError("%s: [env] names must be upper-case identifiers" % f)
    if "cost" in d:
        if d["cost"] != "reported":
            raise ProviderError('%s: cost must be "reported" (the provider\'s responses carry their own cost) '
                                "or absent" % f)
        if "prices" in d:
            raise ProviderError("%s: cost and [prices] are alternatives: give one of them" % f)
        out["cost"] = "reported"
    if "prices" in d:
        out["prices"] = _check_prices(f, agent, d["prices"], partial)
    return out


def _parse_preset(agent, f):
    try:
        with open(f, "rb") as fh:
            d = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ProviderError("%s: %s" % (f, e)) from None
    if set(d) - _PRESET_KEYS:
        raise ProviderError("%s: unknown field(s): %s" % (f, ", ".join(sorted(set(d) - _PRESET_KEYS))))
    if d.get("name") != f.stem:
        raise ProviderError("%s: name %r must equal the file name %r" % (f, d.get("name"), f.stem))
    upstream = _check_upstream(f, d.get("upstream"))
    shared = _check_fields(f, agent, d)
    creds = d.get("credentials")
    if (not isinstance(creds, list) or not creds
            or any(c not in CREDENTIAL_KINDS for c in creds)):
        raise ProviderError("%s: credentials must be a non-empty list of: %s"
                             % (f, ", ".join(CREDENTIAL_KINDS)))
    key_header = d.get("key_header", "x-api-key")
    if key_header not in _KEY_HEADERS:
        raise ProviderError("%s: key_header must be one of: %s" % (f, ", ".join(_KEY_HEADERS)))
    return Preset(agent=agent, name=f.stem, upstream=upstream, path=shared.get("path", ""),
                  credentials=tuple(creds), key_header=key_header, env=shared.get("env", {}),
                  models=shared.get("models", {}), model=shared.get("model", ""),
                  prices=shared.get("prices", {}), cost=shared.get("cost", ""))


def _scan(agent, directory):
    out = {}
    if not directory.is_dir():
        return out
    for f in sorted(directory.glob("*.toml")):
        if not f.is_file():
            continue
        if not NAME_RE.fullmatch(f.stem):
            raise ProviderError("%s: preset file names must match %s" % (f, NAME_RE.pattern))
        out[f.stem] = _parse_preset(agent, f)
    return out


def contributed_dirs(agent, libexec=None, roots=None):
    """The preset directories installed integrations give the `provider.presets.<agent>` point.
    ROOTS (a list of integration roots) replaces the usual search."""
    import nsight_integrations
    here = Path(libexec) if libexec is not None else Path(__file__).resolve().parent
    if roots is None:
        roots = nsight_integrations.default_roots(here)
    return nsight_integrations.discover(roots).contributions("provider.presets." + agent)


def load_presets(agent, nsight_home, libexec=None, roots=None):
    """Shipped presets, then those installed integrations contribute, then the operator's files:
    each overrides (or adds to) the ones before it by name."""
    _check_agent(agent)
    presets = _scan(agent, shipped_dir(libexec) / agent)
    for d in contributed_dirs(agent, libexec, roots):
        presets.update(_scan(agent, d))
    presets.update(_scan(agent, Path(nsight_home) / "presets" / agent))
    return presets


def load_selection(agent, nsight_home):
    """The parsed provider/<agent>.toml, or None when the operator has not configured it."""
    _check_agent(agent)
    f = Path(nsight_home) / "provider" / (agent + ".toml")
    try:
        with open(f, "rb") as fh:
            d = tomllib.load(fh)
    except FileNotFoundError:
        return None
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ProviderError("%s: %s" % (f, e)) from None
    if set(d) - _SELECTION_KEYS:
        raise ProviderError("%s: unknown field(s): %s" % (f, ", ".join(sorted(set(d) - _SELECTION_KEYS))))
    try:
        _check_name("preset", d.get("preset"))
    except ProviderError as e:
        raise ProviderError("%s: %s" % (f, e)) from None
    return d


# ---------------------------------------------------------------- resolution


@dataclass(frozen=True)
class Resolved:
    agent: str
    preset: Preset
    credential_kind: str
    secret_file: Path  # the host's credential file: validated here, read only by the proxy


def _check_credential_file(agent, nsight_home, kind):
    """The host's credential file for KIND, checked: it exists, only the operator can read it, and
    it has the shape the proxy needs. The proxy alone reads it."""
    name = "auth.json" if kind == "login" else "secret"
    f = Path(nsight_home) / "credentials" / agent / name
    text = nsight_credential.read_text(nsight_home, agent, name, ProviderError, "nsight configure " + agent)
    if text is None:
        raise ProviderError("no credential for %s (%s); run 'nsight configure %s'" % (agent, f, agent))
    if kind == "login":
        try:
            tokens = json.loads(text)["tokens"]
            ok = all(isinstance(tokens.get(k), str) and tokens[k]
                     for k in ("access_token", "refresh_token", "account_id"))
        except (ValueError, KeyError, TypeError, AttributeError):
            ok = False
        if not ok:
            raise ProviderError("%s is not a usable login; run 'nsight configure %s'" % (f, agent))
    elif not text.strip():
        raise ProviderError("%s is empty; run 'nsight configure %s'" % (f, agent))
    return f


def resolve(agent, nsight_home, libexec=None):
    """Selection + preset + credential for AGENT, with the selection's overrides applied."""
    _check_agent(agent)
    sel = load_selection(agent, nsight_home)
    if sel is None:
        raise ProviderError("%s has no provider configured; run 'nsight configure %s'" % (agent, agent))
    presets = load_presets(agent, nsight_home, libexec)
    name = sel["preset"]
    if name not in presets:
        raise ProviderError("%s: unknown preset %r (have: %s); run 'nsight configure %s'"
                             % (agent, name, ", ".join(sorted(presets)), agent))
    p = presets[name]
    kind = sel.get("credential")
    if kind not in p.credentials:
        raise ProviderError("preset %s/%s does not take credential %r (it takes: %s); run 'nsight configure %s'"
                             % (agent, name, kind, ", ".join(p.credentials), agent))
    if kind == "login" and agent not in LOGIN_AGENTS:
        raise ProviderError("a %s login is not supported yet; run 'nsight configure %s' and choose another "
                             "credential" % (agent, agent))
    # Overrides from the selection file merge over the preset.
    f = Path(nsight_home) / "provider" / (agent + ".toml")
    changes = _check_fields(f, agent, sel, partial=True)
    changes["upstream"] = _check_upstream(f, sel["upstream"]) if "upstream" in sel else p.upstream
    if "env" in changes:
        changes["env"] = {**p.env, **changes["env"]}
    if "models" in changes:
        changes["models"] = {**p.models, **changes["models"]}
    if "cost" in changes:
        changes["prices"] = {}  # the selection's cost replaces the preset's prices
    elif "prices" in changes:
        changes["cost"] = ""  # the selection's prices replace the preset's reported cost
        # A selection row of a preset's glob merges over it by token kind; a new glob is added as given.
        prices = {**p.prices, **changes["prices"]}
        prices["models"] = dict(p.prices.get("models", {}))
        for glob, row in changes["prices"].get("models", {}).items():
            prices["models"][glob] = {**prices["models"].get(glob, {}), **row}
        if set(prices) != {"as_of", "source", "models"} or not prices["models"]:
            raise ProviderError('%s: preset %s/%s has no [prices], so this [prices] needs as_of, source and at '
                                'least one [prices.models."<model glob>"]' % (f, agent, name))
        if len(prices["models"]) > MAX_PRICE_ENTRIES:
            raise ProviderError("%s: [prices.models] and the preset's together have %d entries; at most %d"
                                % (f, len(prices["models"]), MAX_PRICE_ENTRIES))
        changes["prices"] = prices
    p = replace(p, **changes)
    return Resolved(agent=agent, preset=p, credential_kind=kind, secret_file=_check_credential_file(agent, nsight_home, kind))


PORTS = {"claude": 8201, "codex": 8202}      # credproxy's loopback port for each agent
PLACEHOLDERS = {"api-key": "PLACEHOLDER-KEY-0123456789", "setup-token": "PLACEHOLDER-OAT",
                "login": "PLACEHOLDER-LOGIN"}
CREDENTIALS_IN_PROXY = "/credentials"        # where the proxy container sees credentials/<agent>/


def _loopback(agent):
    return "http://127.0.0.1:%d" % PORTS[agent]


def agent_environment(r):
    """The variables the agent process gets. The credential is a placeholder: the real one is
    in the proxy container (credproxy), which the agent reaches on loopback. This is the one
    place that decides what the agent holds."""
    p = r.preset
    placeholder = PLACEHOLDERS[r.credential_kind]
    env = {}
    if r.agent == "claude":
        env["ANTHROPIC_BASE_URL"] = _loopback("claude")
        env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"  # the only host allowed is the provider's
        if r.credential_kind == "setup-token":
            env["CLAUDE_CODE_OAUTH_TOKEN"] = placeholder
        elif p.key_header == "bearer":
            env["ANTHROPIC_AUTH_TOKEN"] = placeholder
        else:
            env["ANTHROPIC_API_KEY"] = placeholder
        for tier, model in p.models.items():
            env["ANTHROPIC_DEFAULT_%s_MODEL" % tier.upper()] = model
        env.update(p.env)
    else:
        env["NSIGHT_CODEX_KEY"] = placeholder  # the variable the provider's env_key names
        env.update(p.env)
    return env


def codex_config(r):
    """The Codex config the host renders for a session: the provider, which is credproxy on loopback
    (the credential is a placeholder), and the model if the preset pins one. Values were validated
    on load, so JSON strings are valid TOML strings."""
    p = r.preset
    q = json.dumps
    lines = ["# nsight: model provider", 'model_provider = "nsight"']
    if p.model:
        lines.append("model = %s" % q(p.model))
    lines += ["", "[model_providers.nsight]", "name = %s" % q(p.name),
              "base_url = %s" % q(_loopback("codex") + p.path), 'env_key = "NSIGHT_CODEX_KEY"',
              'wire_api = "responses"']
    return "\n".join(lines) + "\n"


def _generation_path(r):
    """The one request path (as the agent sends it, before the upstream prefix) that generates."""
    return "/v1/messages" if r.agent == "claude" else (r.preset.path or "") + "/responses"


def path_allow(r):
    """The paths credproxy forwards for the agent: the ones its CLI calls. The generation path is
    the counted one (usage_route); the others (Claude's token count, the model lists) spend
    nothing, so nothing forwarded spends without being counted."""
    if r.agent == "claude":
        return [_generation_path(r), "/v1/messages/count_tokens", "/v1/models", "/v1/models/"]
    return [_generation_path(r), (r.preset.path or "") + "/models"]


def usage_route(r):
    """What credproxy counts for the agent: the format of its responses and the exact request path
    that generates them."""
    route = {"format": USAGE_FORMAT[r.agent], "path": _generation_path(r)}
    if r.preset.cost == "reported":
        route["report_cost"] = True  # credproxy also sums the cost each response reports
    return route


def prices_file(r):
    """The text of the session's prices.json: the prices, or for a preset whose provider reports
    each response's cost a marker saying so; None when the preset has neither."""
    if r.preset.cost == "reported":
        return json.dumps({"version": 1, "format": USAGE_FORMAT[r.agent], "cost": "reported",
                           "source": "the provider reports each response's cost"}, indent=2) + "\n"
    p = r.preset.prices
    if not p:
        return None
    return json.dumps({"version": 1, "format": USAGE_FORMAT[r.agent], "as_of": p["as_of"],
                       "source": p["source"], "models": p["models"]}, indent=2) + "\n"


def home_path(path):
    """PATH for display: ~/... when it is under the home directory."""
    home = str(Path.home())
    text = str(path)
    return "~" + text[len(home):] if text == home or text.startswith(home + os.sep) else text


def unpriced_fix(r, nsight_home, alternative):
    """How to make an inference budget usable on R's unpriced preset: the file to add [prices] to,
    or ALTERNATIVE (the way to drop the budget)."""
    return ('add [prices] (as_of, source and [prices.models."<model glob>"] rows) to %s, or %s'
            % (home_path(Path(nsight_home) / "provider" / (r.agent + ".toml")), alternative))


def routes(r):
    """The credproxy routes file (no secret in it) for the resolved provider. The route counts the
    agent's tokens; require_counters is False here, the caller sets it when a cap needs the counts."""
    p = r.preset
    u = urlsplit(p.upstream)
    route = {"name": r.agent, "listen": PORTS[r.agent], "upstream_host": u.netloc,
             "upstream_prefix": u.path.rstrip("/"),
             "path_allow": path_allow(r)}
    if r.credential_kind == "login":
        route["auth"] = {"kind": "oauth"}
        route["credentials_file"] = "%s/%s/auth.json" % (CREDENTIALS_IN_PROXY, r.agent)
    else:
        if r.agent == "claude" and r.credential_kind != "setup-token" and p.key_header == "x-api-key":
            route["auth"] = {"header": "x-api-key"}
        else:
            route["auth"] = {"header": "authorization", "scheme": "Bearer"}
        route["secret_file"] = "%s/%s/secret" % (CREDENTIALS_IN_PROXY, r.agent)
    route["usage"] = {**usage_route(r), "require_counters": False}
    return {"routes": [route]}


def render_env_file(env):
    """Sorted NAME=<quoted> lines that bash `source` reads back unchanged."""
    return "".join("%s=%s\n" % (k, shlex.quote(env[k])) for k in sorted(env))


def allowlist_regex(pattern):
    """The tinyproxy allowlist regex (POSIX ERE) for PATTERN: a hostname (`api.example.com`), or
    `*.` and one (`*.example.com`: any host under it). Anything else raises ProviderError."""
    wild = isinstance(pattern, str) and pattern.startswith("*.")
    host = pattern[2:] if wild else pattern
    if not isinstance(host, str) or not _HOSTNAME.fullmatch(host):
        raise ProviderError("%r is not a host pattern: give a hostname (api.example.com) or *. and "
                            "one (*.example.com), lowercase, with no scheme, port or path" % (pattern,))
    escaped = host.replace(".", r"\.")  # only '.' is special in a hostname
    return ("^.+\\.%s$" if wild else "^%s$") % escaped


def derived_allowlist(r):
    """tinyproxy allowlist regexes for the provider's upstream host, and for a login's token host."""
    hosts = [urlsplit(r.preset.upstream).hostname]
    if r.credential_kind == "login":
        hosts.append(LOGIN_TOKEN_HOSTS[r.agent])
    return [allowlist_regex(h) for h in hosts]


_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
HOOK_TIMEOUT_S = 30


def proxy_additions(nsight_home, taken_routes, libexec=None, roots=None):
    """What installed integrations add to the credential proxy, from their `proxy` hooks (each is
    run as `proxy NSIGHT_HOME` and prints a JSON object, `{}` when the integration is not set up):
    ([routes], [allowlist regexes], {integration: {NAME: value}}). A hook that fails, or answers
    with anything but `routes` (route objects with a new name), `allowlist` (host patterns, as
    allowlist_regex takes) and `env` (strings), raises ProviderError naming the integration."""
    import nsight_integrations
    here = Path(libexec) if libexec is not None else Path(__file__).resolve().parent
    if roots is None:
        roots = nsight_integrations.default_roots(here)
    routes, allowlist, envs = [], [], {}
    names = {r.get("name") for r in taken_routes}
    for item in nsight_integrations.discover(roots).proxies():
        def bad(why, item=item):
            return ProviderError("%s: %s" % (item.name, why))
        try:
            done = subprocess.run([str(item.proxy), str(nsight_home)], capture_output=True, text=True,
                                  timeout=HOOK_TIMEOUT_S, env=nsight_integrations.host_env())
        except (OSError, subprocess.TimeoutExpired) as e:
            raise bad("its proxy hook did not run (%s)" % (e.strerror if isinstance(e, OSError) else "timed out")) from None
        if done.returncode != 0:
            raise bad(done.stderr.strip() or "its proxy hook failed")
        try:
            answer = json.loads(done.stdout)
        except ValueError:
            raise bad("its proxy hook did not print JSON") from None
        if not isinstance(answer, dict) or set(answer) - {"routes", "allowlist", "env"}:
            raise bad("its proxy hook answers with routes, allowlist and env only")
        mine = answer.get("routes", [])
        if not isinstance(mine, list):
            raise bad("routes must be a list")
        for route in mine:
            name = route.get("name") if isinstance(route, dict) else None
            if not isinstance(name, str) or not NAME_RE.fullmatch(name) or name in names:
                raise bad("each route needs its own plain name (got %r)" % (name,))
            names.add(name)
        hosts = answer.get("allowlist", [])
        if not isinstance(hosts, list):
            raise bad("allowlist must be a list of host patterns")
        try:
            lines = [allowlist_regex(h) for h in hosts]
        except ProviderError as e:
            raise bad("allowlist: %s" % e) from None
        env = answer.get("env", {})
        if not (isinstance(env, dict) and all(isinstance(k, str) and _ENV_NAME.fullmatch(k)
                                              and isinstance(v, str) and "\n" not in v
                                              for k, v in env.items())):
            raise bad("env must map variable names to single-line strings")
        routes += mine
        allowlist += lines
        if env:
            envs[item.name] = env
    return routes, allowlist, envs
