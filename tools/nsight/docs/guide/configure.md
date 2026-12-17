# Configuring

`nsight configure` shows what is set up on this host and what to run next. `nsight configure
claude` and `nsight configure codex` choose each agent's model provider and store its credential.
This page covers the status view, providers and credentials, the credential proxy, and per-agent
overrides.

## The status view

```sh
nsight configure            # the status view
nsight configure --json     # the same rows as JSON
nsight configure help       # every configure command on this host
```

The view has four groups, a readiness line and a closing hint:

| Group | Rows |
|---|---|
| Host | `podman`, `session pod`, `images`, `tools bundle` |
| Model providers | `claude`, `codex` |
| GPU substrates | `local`, `modal`, and any other substrate an installed integration adds |
| Services | `notify`, and any service an installed integration adds |

Each heading says where the group stands. `Host:` is `ready` or `needs attention`. The other
groups name their rows that are `ok`, or say `none configured`; Services is marked `optional`.

Each row has a name, a state word and a detail:

| State | Meaning | Detail |
|---|---|---|
| `ok` | The check passed | What is set up, such as `anthropic / api-key` |
| `not set` | Not set up yet | The command that sets it up |
| `broken` | Set up but unusable | What is wrong, then `-- fix: <command>` |
| `unavailable` | This host cannot offer it | Why, such as local jobs on macOS |

The checks read local files and ask podman; none contacts a provider or a GPU service. A provider
row is `ok` when its preset resolves and its credential file exists, is private and is
well-formed; the key itself is not tested.

The `session pod` row starts a pod made as a session's is and, once the agent image is built, a
container in it started as the agent's is, then removes both. When podman cannot start either, the
row shows podman's reason; `make deps` installs the helpers podman needs.

### The readiness line

A session can be created when every Host row is `ok`, a model provider is `ok`, and a GPU
substrate is `ok`:

```
Ready: claude sessions on local.
```

Otherwise the line names the first thing missing and the command that fixes it:

```
Not ready: no model provider. Next: nsight configure claude
```

### Exit codes

| Code | When |
|---|---|
| 0 | A session can be created |
| 1 | Not ready, or run as root |
| 2 | An unknown option or command |

Run `nsight configure` as your regular user: what it stores goes in your home directory.

### JSON

`nsight configure --json` prints one object:

```json
{
  "ready": true,
  "text": "Ready: claude sessions on local.",
  "rows": [
    {"group": "Model providers", "name": "claude", "state": "ok",
     "summary": "anthropic / api-key", "next": "", "change": "nsight configure claude"}
  ]
}
```

`state` is one of `ok`, `unset`, `broken`, `unavailable` (`unset` is the view's `not set`).
`next` is the command that sets up or fixes the row; `change` is the command that changes it once
it is set up.

### Configure commands

`nsight configure help` lists the commands. Each asks only about what it sets up, and each takes
`--help`.

| Command | Sets up |
|---|---|
| `claude` | Claude Code's model provider and credential |
| `codex` | Codex's model provider and credential |
| `notify` | operator email; see [Email notifications](notifications.md) |
| `local` | this machine's GPU; see [Local GPU jobs](local-gpu.md) |
| `modal` | a Modal API token; see [Modal](modal.md) |

An installed integration adds its own command to the list.

## Model providers

Each agent has its own provider and credential. `nsight configure codex` is needed only for
sessions created with `--backend codex`.

```sh
nsight configure claude
nsight configure codex
```

Each lists the providers (presets), then asks for the credential:

| Agent | Preset | Upstream | Credentials |
|---|---|---|---|
| claude | `anthropic` | `api.anthropic.com` | `api-key`, `setup-token` |
| claude | `openrouter` | `openrouter.ai` | `api-key` |
| codex | `chatgpt` | `chatgpt.com` (your ChatGPT subscription) | `login` |
| codex | `openai` | `api.openai.com` | `api-key` |
| codex | `openrouter` | `openrouter.ai` | `api-key` |

For a Claude subscription, run `claude setup-token` on any machine with Claude Code and choose
`--preset anthropic --credential setup-token`. A Claude subscription login is not available.

### Without menus

```sh
nsight configure claude --preset anthropic --credential api-key          # prompts for the key only
printf '%s\n' "$ANTHROPIC_API_KEY" | nsight configure claude --preset anthropic --credential api-key --secret-stdin
```

| Flag | Does |
|---|---|
| `--preset NAME` | The provider |
| `--credential KIND` | How the credential is given: one the preset takes |
| `--secret-stdin` | Reads the credential from the first line of standard input instead of a prompt |

An empty credential (Enter at the prompt, or an empty first line) keeps the stored one when the
upstream host and credential kind are unchanged. `--secret-stdin` is refused for `--credential
login`.

### Where settings and credentials are stored

| Path | Holds | Mode |
|---|---|---|
| `~/.nsight/provider/<agent>.toml` | The choice: `preset`, `credential`, and any overrides | `0644` |
| `~/.nsight/credentials/<agent>/` | The credential directory | `0700` |
| `~/.nsight/credentials/<agent>/secret` | An API key or setup token | `0600` |
| `~/.nsight/credentials/codex/auth.json` | A ChatGPT login | `0600` |

A credential file readable by group or others is refused with the fix (`chmod 600 <file>`). A
credentials directory that is a symlink is refused.

### When a session picks up a change

Every pod start reads the provider choice: `nsight session create`, and `nsight session resume`
of a stopped session. A running session keeps the provider it started with; quit the agent and
run `nsight session resume <name>` to switch it.

## The credential proxy

The agent never holds the model credential. Each session's pod has two containers: the agent's,
and a proxy container. `~/.nsight/credentials/<agent>/` is mounted into the proxy container alone,
where a credential proxy adds the credential to the agent's requests.

| The agent holds | The proxy container holds |
|---|---|
| A placeholder key | The real credential |
| A loopback URL: `http://127.0.0.1:8201` (Claude), `http://127.0.0.1:8202` (Codex) | The provider's upstream URL |

The credential proxy forwards only the request paths the agent's CLI uses (model calls, model
lists, token counts). `make verify` checks that an agent container can use a credential through
the proxy but cannot read it.

## Codex on a ChatGPT login

```sh
nsight configure codex --preset chatgpt --credential login
```

Build the agent image first (`make build`). The login runs Codex's device flow in a throwaway
container of the agent image: it prints a link and a code. Open the link in a browser, sign in and
enter the code. The login is stored in `~/.nsight/credentials/codex/auth.json` (`0600`).

The proxy container refreshes the login's access token when less than five days of it remain,
rewriting `auth.json`; for a login, the credentials directory is mounted writable into the proxy
container only. A session on a ChatGPT login also allows `auth.openai.com`, where the token is
refreshed. When the login cannot be refreshed, the session does not start, and the proxy log it
prints names the fix: `nsight configure codex`.

## Presets

A preset is a TOML file. The shipped ones are in `~/.local/libexec/nsight/providers/<agent>/`.
To change one or add one, copy it to `~/.nsight/presets/<agent>/<name>.toml` and edit the copy. A
file with a shipped preset's name replaces it.

```toml
# ~/.nsight/presets/claude/my-gateway.toml
name = "my-gateway"                       # must equal the file name
upstream = "https://llm.example.com/anthropic"
credentials = ["api-key"]
key_header = "bearer"                     # send the key as Authorization: Bearer
```

| Field | Takes |
|---|---|
| `name` | The file name without `.toml`: lowercase letters, digits and `-`, 2-32 characters, starting with a letter |
| `upstream` | `https://host[/prefix]`; port 443 only |
| `credentials` | A list of `api-key`, `setup-token`, `login` |
| `key_header` | `x-api-key` (default) or `bearer`; how a Claude API key is sent |
| `path` | Codex: the API path prefix, such as `/v1` |
| `model` | Codex: the model to use |
| `[models]` | Claude: model names by tier, `opus`, `sonnet`, `haiku` |
| `[env]` | Extra environment variables for the agent (upper-case names) |
| `[prices]` | Token prices; see [Cost budgets](cost-budgets.md) |
| `cost` | `"reported"` when the provider's responses carry their own cost; see [Cost budgets](cost-budgets.md) |

The upstream host is added to the session's network allowlist; see [Network](network.md).

## Per-agent overrides

Override single values for one agent in `~/.nsight/provider/<agent>.toml`, below `preset` and
`credential`:

```toml
preset = "anthropic"
credential = "api-key"

[models]
sonnet = "my/other-sonnet"
```

```toml
preset = "openai"
credential = "api-key"
model = "gpt-5.5"
```

| Key | Claude | Codex |
|---|---|---|
| `upstream` | yes | yes |
| `[env]` | yes | yes |
| `[prices]`, `cost` | yes | yes |
| `[models]` (`opus`, `sonnet`, `haiku`) | yes | no |
| `model`, `path` | no | yes |

`[models]` and `[env]` merge over the preset's. A key the agent does not take is refused, and the
provider row in `nsight configure` shows `broken`. For price overrides see
[Cost budgets](cost-budgets.md).

Running `nsight configure <agent>` again rewrites this file to `preset` and `credential` only, and
drops every override (it prints a note naming them). Keep overrides you want to survive in a
preset file under `~/.nsight/presets/<agent>/` instead.
