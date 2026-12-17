# Cost budgets

This page covers what a session spends and how to cap it: the meters, how to set and change a
budget, what happens when one is reached and how to continue, and how the inference meter
measures and prices the agent's model traffic.

Check a session's spend at any time with `nsight session summary <name>`.

## Meters

A meter measures one kind of spend, in US dollars. A budget names a meter.

| Meter | Measures | Comes from |
|---|---|---|
| `inference` | the agent's model traffic, from the tokens each response used | built in |
| `modal` | the Modal Sandboxes the session's jobs ran in | the `modal` integration ([Modal](modal.md)) |

Other installed integrations can declare meters of their own. List the meters on this host:

```sh
nsight session config <name> meters
```

A meter with no budget is measured and shown in the summary, and never stops anything.

## Setting a budget

At create, with a flag (repeatable) or in the spec:

```sh
nsight session create ~/src/my-cuda-app --environment <image> \
    --cost-budget inference=20 --cost-budget modal=50 --max-cycles 30
```

```yaml
limits:
  max_cycles: 30
  cost_usd:
    inference: 20
    modal: 50
```

On an existing session, running or not:

```sh
nsight session config <name> set limits.cost_usd.inference 40    # set or change
nsight session config <name> unset limits.cost_usd.modal          # remove
nsight session config <name>                                      # show the limits
```

A budget is a number of US dollars from 0 to 10,000,000. Budgets are kept in the session's host
record (`~/.nsight/sessions/<name>/host.json`), which the agent cannot change. A change takes
effect at once, on a running session too.

A budget for a meter no installed integration declares is stored with a warning naming the
declared meters, and has no effect. `nsight session config <name>` and
`nsight session summary <name>` mark it.

## What a budget stops

A budget is a soft limit. When a meter's spend reaches its budget, the session starts no new
work:

- **Stopped:** the orchestrator dispatches no new subagent and resumes none, and the meter's
  substrate refuses new jobs.
- **Not stopped:** a subagent or job already running finishes; the orchestrator's own turns
  continue, so it can tell you; what you type in the session reaches the agent.

So spend can pass the budget:

- **inference:** by the rest of the subagent runs under way, plus the orchestrator's turns.
- **modal:** by the job running when the budget was reached, which runs to its end or its time
  limit. [Modal](modal.md#costs) gives the worst case for one job.

For a hard ceiling, set a spend limit with your model provider and on your Modal workspace.

## When a budget is reached

The orchestrator stops dispatching and tells you in the session, with a line naming each meter's
spend and budget:

```
COST BUDGET REACHED: inference has spent $20.14 of its $20.00 budget
```

When [email notifications](notifications.md) are set up, it emails you the same. The spend is
marked `(estimate)` when the meter's coverage is not `complete` ([Coverage](#coverage)). The
open work stays where it was; the session does not close out.

A job the agent submits after the budget is reached is refused before it starts: `nsight-run`
prints the spend and the budget and exits with status 80, and no job is made. The agent then
stops and tells you.

## Continuing after a budget

Raise the budget, or remove it:

```sh
nsight session config <name> set limits.cost_usd.inference 40
```

The limit clears at once. If you are attached, tell the agent to continue. If the session is
detached or stopped, run `nsight session resume <name>` and tell it.

To end the session instead, leave the budget as it is and review and accept what it has:
`nsight session review <name>`, then `nsight session accept <name>`. The final measurement and
close-out review need new subagents, so they run only after you raise the budget.

## The inference meter

### How it is measured

The session's proxy, which forwards every model call, counts the tokens of each response by model
and by kind (input, output, cache reads and writes). It counts the generation calls of Claude
Code (the Messages API) and of Codex (the Responses API); token counting and model listing cost
nothing. The counts are kept in `~/.nsight/sessions/<name>/meters/inference/counts.json`. The
proxy never blocks a request for cost; the budget acts through dispatch, as above.

`nsight session review` runs through a proxy of its own, which is not counted.

The counts are priced when they are read, in one of two ways, set by the provider preset you
chose with `nsight configure claude` or `nsight configure codex` ([Configuring](configure.md)):

| Preset | Priced by |
|---|---|
| priced (`anthropic`, `openai`, `chatgpt`) | its `[prices]` table: tokens of each kind times the model's price |
| reported (`openrouter`) | the cost the provider puts in each response, summed |

A preset has one of the two. The `chatgpt` login and the Claude `setup-token` credential show
what the same traffic would cost on the API, not what your subscription charges.

The shipped prices are list prices at the standard tier, dated by the table's `as_of`. They do
not apply long-context surcharges, batch or priority tiers, data-residency pricing, fast modes or
server-side tool fees. Where those apply to you, override the prices ([below](#overriding-prices)).

### Coverage

Each reading carries a coverage word:

| Coverage | Means |
|---|---|
| `complete` | every response was priced from an exact row of the table, or carried its cost |
| `assumed` | some model had no row of its own and was priced by the `"*"` row |
| `partial` | some tokens could not be priced: a model or token kind with no price, a response that ended early or could not be read, or (on a reported preset) a response with no cost |

A reading that is not `complete` is marked `(estimate)` in the summary and in the budget message.
A `partial` reading leaves some spend out, so the real spend is higher.

### The [prices] table

Prices are US dollars per million tokens, one row per model glob:

```toml
[prices]
as_of = "2026-12-02"
source = "https://platform.claude.com/docs/en/about-claude/pricing"

[prices.models."claude-opus-5-5*"]
input = 4
cache_write_5m = 5
cache_write_1h = 8
cache_read = 0.20
output = 20

[prices.models."*"]
input = 10
cache_write_5m = 12.50
cache_write_1h = 20
cache_read = 1
output = 50
```

| Agent | Token kinds |
|---|---|
| Claude Code | `input`, `output`, `cache_read`, `cache_write_5m`, `cache_write_1h` |
| Codex | `input`, `output`, `cache_read`, `cache_write` |

- A model takes the row of the longest glob that matches its name; the `"*"` row prices every
  model no other row matches.
- A glob is 1-80 characters of letters, digits and `._:/@*+-`. A table holds at most 200 rows,
  and each price is from 0 to 10,000.
- `as_of` and `source` are quoted strings saying when and where the prices were taken.

### Overriding prices

Put a `[prices]` table in your provider selection file, `~/.nsight/provider/claude.toml` or
`~/.nsight/provider/codex.toml`, which `nsight configure` wrote. A row whose glob the preset has
merges into that row by token kind; a row with a new glob is added as given, and tokens of a kind it
leaves out make that model's coverage `partial`. To lower Opus 5.5's output price from the
shipped $20 to $18:

```toml
# ~/.nsight/provider/claude.toml
preset = "anthropic"
credential = "api-key"

[prices.models."claude-opus-5-5*"]
output = 18
```

A change takes effect at the session's next start: `create`, or `resume` of a stopped session.

To price a preset that has no `[prices]`, give the whole table (`as_of`, `source` and at least
one row) in the selection file, or copy the preset to `~/.nsight/presets/<agent>/<name>.toml`
(the same name replaces the shipped one) and add it there. For a provider whose responses carry
their cost, put `cost = "reported"` at the top of the file instead. A `[prices]` table in the
selection file replaces a preset's reported cost, and `cost = "reported"` there replaces a
preset's prices.

### An inference budget needs prices

A preset with no `[prices]` whose provider does not report cost cannot measure dollars. An
inference budget on it is refused:

- `nsight session create` refuses before it clones, naming the file to add `[prices]` to, or
  telling you to drop the `inference` budget.
- `nsight session resume` refuses to restart the session, naming the same file, or the command
  that removes the budget.
- `nsight session config <name> set limits.cost_usd.inference <usd>` stores the budget with a
  warning that the session cannot start with it.

Without an inference budget such a preset runs normally; `nsight session summary` shows its
tokens and `inference unpriced` in place of dollars.
