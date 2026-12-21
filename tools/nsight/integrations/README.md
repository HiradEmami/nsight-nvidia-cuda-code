# integrations/

Each directory here is an integration: something the core runs without, found by scanning
(`libexec/nsight_integrations.py`), never named by the core.

```
integrations/<name>/
  integration.toml    name, description, and what the integration contributes (see
                      libexec/nsight_integrations.py for the descriptor)
  host/               installed on the operator's host: session helper, configure handler,
                      the broker, the proxy hook, a requirements.txt for the integration's own
                      Python environment (made by `nsight configure <name>` at
                      $NSIGHT_HOME/<name>/venv; an integration without packages has none)
  agent/              baked into the agent image (and installed on the host, which reads what
                      the agent's side declares): bin/ (executables put on the agent's PATH),
                      session_view.py, knowledge/ (knowledge domains)
  tests/              the integration's tests (`tests/run` runs them)
```

`make install` runs `nsight-integrations install --side host`, which copies each descriptor, `host/` and
`agent/` to `$LIBEXEC/integrations/<name>/`; the agent image build runs `--side agent`, which copies each
descriptor and `agent/` to `/usr/local/libexec/nsight/integrations/<name>/`, merges its `agent/knowledge/`
domains into the knowledge tree and puts its `agent/bin/` on the PATH.

The core has no substrate of its own: a session runs GPU jobs on whichever integration provides the
kind its spec names. The model-provider presets in `libexec/providers/` (anthropic, openai, openrouter,
chatgpt) are the core's; an integration adds more under the `provider.presets.claude` and
`provider.presets.codex` points of `[contributes]`.

A broker listens on a unix socket in the session's clone, which the agent reaches through the clone's
mount. Where podman runs in a VM (macOS) a container cannot connect to a host socket, so `nsight` forwards each
live broker socket into the VM and mounts them into the agent's container (`libexec/nsight-socket-forward`); an
integration's agent-side client looks for its socket in `$NSIGHT_BROKER_SOCKET_DIR` when that is set, else in
the clone (`nsight_substrate.BrokerClient` does).

`nsight configure` shows each integration's setup state. The descriptor's `[status] run = "host/status"`
names an executable that prints one JSON object (`state`: `ok`, `unset`, `broken` or `unavailable`;
`summary`: one line; `next`: the command that sets it up). It reads files and local facts and does not
ask the service; a `nsight configure <name>` handler verifies what it saves. An integration with a
`[configure] configured` file and no status shows as saved or not set.

An integration that spends money declares its meter in the descriptor:

```toml
[meter]
name = "demo"        # the meter's name; default: the integration's name
essential = true     # default true: the meter holds the loop at its budget
```

The operator's budget for it is `limits.cost_usd.<name>` in the session's host record. Meter names
are unique across integrations. `inference` is reserved for the core's meter of the session's
model traffic: an integration named `inference`, or one whose meter is named `inference`, is not
loaded (`nsight configure` prints the reason). The integration's broker enforces the budget with
`nsightbrokers.budget.meter(...)`, which keeps the ledger of the spend already made (`check` declines a
job once spend has reached the budget, `charge` adds spend), reads the budget from the host record at every
check, and publishes its reading, with `meter` and `essential`, to
`$NSIGHT_HOME/sessions/<session>/meters/<name>.json`, which the agent reads at `.nsight/meters`. A
substrate says what each phase cost (`PhaseResult.cost_usd`) and what a job a dead broker left is
charged (`unfinished_cost`); the broker charges both. A reading
is `{meter, essential, unit, spent, cap, coverage, as_of}`. While spend has reached the budget,
`nsight-frontier` opens with a `COST BUDGET REACHED` line, a hook refuses the orchestrator's dispatches
other than `nsight-notify` and the orchestrator
notifies the operator with `nsight-notify`; with `essential = false` the meter never holds the
loop. A descriptor without `[meter]` has no budget.

## Writing a substrate

A substrate is an integration whose jobs `nsight-run` sends through a per-session broker. Start from
`local/`, which is complete and runs on one host; `tests/fake_substrate.py` is the smallest
complete substrate, a phase run as a plain process.

- **The descriptor:** `[broker]` (its state directory under `$NSIGHT_HOME`) and `[substrate]` (the
  kind), as `libexec/nsight_integrations.py` documents them, and `[host] session`. The agent side
  needs no code: `nsight_substrate.client_for` makes every kind's client from the descriptor.
- **The substrate:** a class that supplies what `libexec/nsightbrokers/substrate.py` lists: the
  pin (`check_pin`, `prepare`), admission (`admit`), one phase at a time (`phase`), `cancel`,
  `describe`, `forget`, and the limits. The broker (`nsightbrokers/broker.py`) does the rest: the
  wire, the trees, the build plan, the records, the summary and copying back.
- **The launcher:** `host/broker` builds a `nsightbrokers.broker.Broker` on the substrate and
  calls `nsightbrokers.server.serve` on `<clone>/.nsight/<name>.sock`
  (`nsight_integrations.broker_socket`). A broker whose transport holds the operator's credential
  uses `nsightbrokers.broker.venv_main`, which adds `--forget`.
- **The session helper:** `host/session` is a `nsightbrokers.lifecycle.SessionHelper` (start, stop,
  remove, status beside the pod). An integration with a credential and its own Python
  environment uses `venv_helper`. With `forget=True`, `nsight session rm` runs the launcher with
  `--forget`, which calls `substrate.forget()` to remove what the session keeps on the substrate.
- **The store** (`nsightbrokers/store.py`) keeps builds between jobs: `DirStore` for directories
  on the broker's host (local), `RemoteStore` for directories where the jobs run, `ImageStore`
  for images that hold builds (Modal).
- **The job runtime** (`nsightbrokers/runtime/`, laid out by `nsightbrokers/jobspec.py`) is what runs
  inside a job: `build`, `run`, `probe`, and `compile` for a store of images. The broker writes
  the spec and packs a phase's input (`jobspec.pack_input`); the substrate runs the runtime's
  script in the session's environment image with the tools bundle at `jobspec.TOOLS`. A remote
  substrate ends a run with `runtime/finish`, or runs `jobspec.RUN`, which does, and unpacks the
  result tar it returns with `trees.extract_results`.
- **The tests:** mix `Transport` from `tests/test_wire_contract.py` into the substrate's wire
  test, and add its own describe, pin, submit and summary tests, as
  `local/tests/test_wire_contract_local.py` does.
