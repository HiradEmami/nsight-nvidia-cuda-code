# Network

The agent reaches the network only through its session's proxy, which allows the hosts on the
session's allowlist and refuses the rest. This page covers what the allowlist holds, how to add
and remove hosts for every session or for one running session, and the egress log of every host
a session asked for.

## What the allowlist holds

A session's allowlist is built each time its pod starts, from three layers:

| Layer | Holds | Changed with | Takes effect |
|---|---|---|---|
| Derived | The model provider's upstream host (plus `auth.openai.com` for a ChatGPT login), and hosts an installed integration adds | `nsight configure claude\|codex`, or the integration's own configure command | At the next pod start |
| Global | `~/.nsight/allowlist`: hosts you add for every session | `nsight allowurl`, `nsight rejecturl` | At the next pod start |
| Session | The running proxy's own list | `nsight session allowurl`, `nsight session rejecturl` | At once; gone at the next pod start |

Nothing else is allowed. Package registries, source hosts and model hubs are not on the list: add
each one a session needs, or download on the host and give the result to the session with
`--mount` (see [Sessions](sessions.md)).

A pod starts at `nsight session create`, at `nsight session resume` of a stopped session, and at
`nsight session review` (its own review pod). A running session keeps the list it started with
plus its session-layer changes.

An HTTPS connection through the proxy goes to port 443 only. A plain-HTTP request to an allowed
host is relayed too, on whatever port it names.

## Host patterns

| Pattern | Matches |
|---|---|
| `example.com` | `example.com` only |
| `*.example.com` | Any host under it: `api.example.com`, `a.b.example.com`; not `example.com` itself |

A pattern is a lowercase hostname, or `*.` followed by one. It takes no scheme, port or path:
`https://example.com`, `example.com:443` and `example.com/x` are refused. When any pattern in a
command is refused, the command changes nothing and exits 1. To allow a domain and every host
under it, give both patterns.

## Every new session: the global allowlist

```sh
nsight allowurl pypi.org files.pythonhosted.org    # add one or more hosts
nsight rejecturl files.pythonhosted.org            # remove one or more hosts
```

`~/.nsight/allowlist` holds the proxy's regular expression for each pattern
(`^pypi\.org$`, `^.+\.example\.com$`), one per line. Use the commands rather than editing it.

## One running session: the session allowlist

```sh
nsight session allowurl <name> example.com *.example.com
nsight session rejecturl <name> example.com
```

The proxy rereads its list at once. The change is not saved: it is gone when the session's pod
next starts, such as `nsight session resume` of a stopped session. To keep a host, also add it
with `nsight allowurl`. The command fails when the session is not running.

`nsight session rejecturl` removes a host from the running list whichever layer it came from,
the provider's host included, until the pod next starts.

## Command results

| Output | Meaning | Exit |
|---|---|---|
| `added '<pattern>' to ...` | Added | 0 |
| `removed '<pattern>' from ...` | Removed | 0 |
| `'<pattern>' already in ...` | Nothing to add | 0 |
| `'<pattern>' not found in ...` | Nothing to remove | 1 |
| `... did not reread its allowlist; the change applies when it restarts` | The running proxy kept its old list | 1 |

## The egress log

The proxy logs every host the agent asks it for, refused ones included, and each model call the
credential proxy makes with the session's credential. When a session's pod stops, `nsight` copies
both out of the proxy container into
`~/.nsight/sessions/<name>/egress/<UTC time>-<pod>/`, for example
`egress/20261216T093012Z-brave-quiet-river/`. A review pod's records land beside them, named
`<name>-review`.

| File | Holds |
|---|---|
| `tinyproxy.log`, `tinyproxy.log.1` | Each connection and refusal, newest last; the log rotates at 8 MiB into `.1` |
| `proxy.log` | The proxy container's output: a line per model call, login refreshes; its newest 8 MiB |

A session keeps its newest 64 MiB of these, dropping whole pods' records, oldest first.
`nsight session share <name>` bundles them under `egress/`; `nsight session rm <name>` deletes
them.

## Inspecting a running session

The proxy container is `nsight-<name>-proxy`.

```sh
podman exec nsight-<name>-proxy tail -f /var/log/tinyproxy/tinyproxy.log   # requests as they happen
podman exec nsight-<name>-proxy cat /etc/tinyproxy/allowlist               # the active allowlist
```

The active allowlist shows the proxy's regular expressions: all three layers merged.
