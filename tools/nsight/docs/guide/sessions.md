# Sessions

This page is the reference for `nsight session`: every verb and flag, the session spec and its
fields, what freezes at the baseline and how you change it after, how to write the gate and the
benchmark, the cycle limit, and the Codex backend. The [README](../../README.md) introduces
sessions; start there.

## Where a session lives

| What | Where |
|---|---|
| The clone the agent works in | `~/.nsight-sessions/<name>/` |
| The agent's branch | `nsight/<name>` in the clone; `accept` copies it to your repository |
| The session config | `~/.nsight-sessions/<name>/.nsight/session.yaml` |
| The host record (limits, source, backend) | `~/.nsight/sessions/<name>/host.json` |

`NSIGHT_SESSIONS` moves the clones and `NSIGHT_HOME` moves `~/.nsight`.

## Names and aliases

`create` gives each session a generated name of three words (`brave-quiet-river`). The name, the
branch and the paths never change. An alias is a second name of your own: set it with
`create --alias <alias>` or `nsight session alias <name> <alias>`, and every `<name>` argument
takes either. An alias is 3-64 lowercase letters, digits and hyphens, unique among names and
aliases. Setting it again replaces it; `nsight session alias <name> --clear` removes it.

## The verbs

`nsight help session` lists every verb; `nsight session <verb> --help` or
`nsight session help <verb>` shows one.

| Command | Does |
|---|---|
| `create <repo> --environment <image> [flags]` | clone the repository, name the session, start the agent |
| `ls [--running] [--limit N]` | list sessions, most recently active first |
| `resume <name> [--headless]` | reattach to a running session, or restart a stopped one |
| `summary <name>` | what the session is, then its spend, tokens, tool use and duration |
| `review <name>` | the diff and an analysis of it |
| `accept <name>` | fetch `nsight/<name>` into your repository |
| `inject <name> <src> [<dest>]` | copy files or directories into the clone |
| `share <name> [<dest-dir>]` | bundle the session's traces and records as a `.tar.gz` |
| `rm [--force] [--yes] <name>...` | delete sessions |
| `rm --older-than <Nh\|Nd\|Nw> [--yes]` | delete sessions inactive longer than that |
| `alias <name> <alias>` / `alias <name> --clear` | set or remove an alias |
| `allowurl <name> <host>...` / `rejecturl <name> <host>...` | change a running session's allowlist until its next start ([Network](network.md)) |
| `config <name> [verb]` | show or change the session's settings ([below](#changing-settings-session-config)) |

### create

```sh
nsight session create <repo> --environment <image> [--branch <ref>] [--alias <alias>]
    [--mount <host>[:<container>]] [--backend claude|codex] [--no-image-check] [--headless]
    [--spec <file>] [spec flags] [--no-intake]
```

| Flag | Does |
|---|---|
| `--environment <image>` | the registry image every job runs in; required, here or in the spec |
| `--branch <ref>` | base the session on this branch or tag; default is the repository's current `HEAD` |
| `--alias <alias>` | give the session a second name |
| `--mount <host>[:<container>]` | mount host data into the agent and its jobs, always read-only; repeatable ([Environments and jobs](environments-and-jobs.md)) |
| `--backend claude\|codex` | the agent; default `claude` ([Codex](#the-codex-backend)) |
| `--no-image-check` | do not ask the registry whether the image exists |
| `--headless` | start without attaching your terminal |
| `--spec <file>` | read the session spec from a YAML file ([The session spec](#the-session-spec)) |
| `--no-intake` | refuse to start unless the spec has everything the session needs |

The spec flags (`--gate`, `--goal`, `--cost-budget`, ...) are listed with the spec fields below.

**What the repository must be.** The path is a main git repository whose `.git` is a directory
you own. A git worktree, a submodule checkout (both have a `.git` file) or a `.git` symlink is
refused, at `create` and again at `accept`: run `create` on the main repository instead.

**Git identity.** The session's commits are made with the `user.name` and `user.email` of the
source repository. Without them `create` warns and commits as
`nsight-agent <nsight-agent@localhost>`; set yours with `git config --global` before creating,
or in the clone with `git -C ~/.nsight-sessions/<name> config user.name ...`.

**What create checks before it clones.** The spec and every flag, the inference budget against
the provider's prices ([Cost budgets](cost-budgets.md#an-inference-budget-needs-prices)), the
environment image in its registry (a missing tag, or a private image with no `podman login`, is
refused; an unreachable registry only warns), the podman version, and that the substrate offers
the GPU named. Any failure stops `create` with nothing made.

**A create that fails.** When `create` stops before the agent starts (podman could not start the
pod, the proxy was not ready, you pressed ctrl-c), it removes what it made and exits non-zero
with:

```
nsight: session <name> was not created; what was made for it is removed. nsight configure checks this host.
```

Run `nsight configure` to find the cause. Once the agent has started, a dropped terminal leaves
the session running.

### Attaching, detaching and resuming

`create` and `resume` attach your terminal to the agent. Detach with `ctrl-\ ctrl-q`; the agent
keeps running. A closed terminal or a dropped SSH connection detaches the same way.

`nsight session resume <name>` reattaches to a running agent. On a stopped one it restarts the
pod and resumes the agent's conversation where it left off. A restart refuses a
`.nsight/session.yaml` that does not validate and names what is wrong; fix the file, or set the
field with `nsight session config`, then resume again.

`--headless`, on `create` or `resume`, starts the agent without attaching your terminal; use it
from scripts. Everything else about the session is the same, and `nsight session resume <name>`
attaches later. The command returns once the agent has stayed up for a second; an agent that
exits sooner has its log printed and its pod stopped, and the command exits non-zero.
`resume --headless` on a running session prints that it is already running and exits 0.

### ls

`nsight session ls` prints each session's name, source repository, alias, goal, and the time it
was created and last active. `--running` lists only sessions whose agent is running;
`--limit N` stops after `N`.

### summary and review

`nsight session summary <name>` prints what the session is (source, environment, goal, config,
what froze at the baseline and every change to it since, integrations), then its spend against
any budget, measured tokens, tool use and duration.

`nsight session review <name>` starts a review agent in a pod of its own, with the clone mounted
read-only, so a running session is not disturbed. It examines the diff and reports on it, and
prints the summary when it finishes.

### accept

`nsight session accept <name>` prints the summary, then fetches branch `nsight/<name>` from the
clone into your repository, without tags. It creates `nsight/<name>` there, or moves it forward.
It never checks out, merges or touches your working tree, and it prints the commands to diff and
merge:

```sh
git -C <repo> diff <base>..nsight/<name>
git -C <repo> merge nsight/<name>
```

Accept refuses, and changes nothing, when:

| Refusal | Recover with |
|---|---|
| your `nsight/<name>` has commits the session's does not (it lists up to 10) | keep them: `git -C <repo> branch -m nsight/<name> nsight/<name>-mine`; or discard them: `git -C <repo> branch -D nsight/<name>`; then accept again |
| `nsight/<name>` is checked out in a worktree and must move | check out another branch there, then accept again |
| the source is a worktree, a submodule or not yours | accept cannot fetch into it; the session's source must be a main repository |

Run `accept` again after more work; it moves the branch forward each time.

### inject

`nsight session inject <name> <src> [<dest>]` copies a file or directory from the host into the
clone: test vectors, reference outputs, anything too large or private to commit. `<dest>` is
relative to the clone's root and defaults to the source's name. A directory is merged in (files
overwritten, nothing deleted). The destination is added to the clone's `.git/info/exclude`, so
the agent does not commit it.

### rm

`nsight session rm <name>...` deletes each session: its clone, its host record and its pod. It
asks first when a session has uncommitted changes. A running session is refused; `--force` stops
it and removes it. `--yes` never asks.

`nsight session rm --older-than 4w` lists every session inactive longer than four weeks (units
`h`, `d`, `w`), marks those with uncommitted changes, and asks once. It skips running sessions,
and refuses `--force`.

Removal deletes what an integration kept for the session (on Modal, its kept build images and
compiler cache) and names anything it could not delete, or work it reports as still going.

### share

`nsight session share <name> [<dest-dir>]` writes `nsight-trace-<name>-<timestamp>.tar.gz` to
`<dest-dir>` (default `$HOME`). It holds the orchestrator's and every subagent's conversation,
the session's records (the event log, goal, config, job records and logs), the host
record, the broker records, and the proxy logs of every host the agent asked for. It leaves out
builds, profiles and other large artifacts. Send it when you report a problem.

## The session spec

The spec is what the session needs from you: commands, goal, constraints, substrate, environment
and limits. Give it in a YAML file with `--spec`, as flags, or both; a flag wins over the file.
The orchestrator asks for what is missing when the session starts.

```yaml
goal:
  objective: the convolution kernel at least 2x faster, output unchanged
  done_when: 2x reached, or no worthwhile change remains
  context_file: notes/background.md   # or context: <text>
commands:
  build: make
  gate: bash gate.sh
  bench: ./bench --size 1048576
constraints:
  - edit only kernel.cu
  - keep FP32 accumulation
notes:
  - notes/test-vectors.md
substrate: modal:h100                 # or local; also {kind: modal, gpu: h100}
environment: nvcr.io/nvidia/cuda:13.2.1-devel-ubuntu24.04
limits:
  max_cycles: 30
  cost_usd:
    inference: 20
    modal: 50
```

| Field | Flag | Holds |
|---|---|---|
| `goal.objective` | `--goal <text>` | what to achieve |
| `goal.done_when` | `--done-when <text>` | when the session is done; give it with `objective` |
| `goal.context` / `goal.context_file` | `--goal-context <file>` | background for the goal |
| `commands.build` | `--build <cmd>` | the build; `none` when there is nothing to build |
| `commands.gate` | `--gate <cmd>` | the correctness check every change must pass |
| `commands.bench` | `--bench <cmd>` | the workload to measure, when the gate is not the measurement |
| `constraints` | `--constraint <text>` (repeatable) | rules every change keeps |
| `notes` | `--notes <file>` (repeatable) | files every role reads before it acts |
| `substrate` | `--substrate <kind>[:<gpu>]` | where jobs run: `local`, or `modal:<gpu>` |
| `environment` | `--environment <image>` | the registry image every job runs in |
| `limits.max_cycles` | `--max-cycles <n>` | pause the loop after this many cycles |
| `limits.cost_usd.<meter>` | `--cost-budget <meter>=<usd>` (repeatable) | a spend budget for one meter ([Cost budgets](cost-budgets.md)) |

- `--constraint` flags replace the file's whole `constraints` list.
- `substrate` takes the kinds the installed integrations add: `local`, `modal`, and others an
  installed integration adds. `local` finds this machine's GPU; every other kind needs the GPU
  named. A GPU name is not checked against the substrate's list until the first job.
- Relative paths in the file (`context_file`, `notes`) resolve from the file's directory. Paths
  given as flags (`--spec`, `--goal-context`, `--notes`) resolve from the current directory.
- `create` validates the whole spec before it clones. An unknown field, a bad value, a goal with
  only one of `objective` and `done_when`, a missing notes file or two notes files with the same
  name is an error naming the field.

**`--no-intake`** makes a spec that lacks something the session needs an error instead of a
question. It requires `commands.build`, `commands.gate`, `goal.objective`, `goal.done_when` and
`substrate`, with the GPU for any substrate but `local`. Use it with `--headless` to start a
session from a script that asks nothing:

```sh
nsight session create ~/src/my-cuda-app --spec run.yaml --no-intake --headless
```

### The goal and its context

The goal (`objective`, `done_when` and the context) goes to the orchestrator alone. Each role
gets one task at a time from it. Write the objective as the result you want and `done_when` as a
test the orchestrator can apply: a target number, or "no worthwhile change remains". Put
background the orchestrator needs to plan (what the code does, what was tried, where the time
goes) in the context.

### Notes

Notes are files every role reads before it acts: how to run the test vectors, a numerical
tolerance and why, a library's quirks. `create` copies each to `.nsight/notes/` in the clone, and
each role, and the orchestrator, starts with the list of them and an instruction to read each one.
Put facts every role needs in notes; put what only planning needs in the goal's context.

## Changing settings: session config

The build, gate and bench commands, the constraints and the substrate are recorded when the
session records its baseline (its first cycle, which measures the untouched code). From then on
they are frozen: the agent cannot change them, and you change them from the host. The
environment is yours alone from the start, and so are the limits, which the host record keeps out
of the agent's reach.

```sh
nsight session config <name>                         # show session.yaml and the limits
nsight session config <name> get <field>             # one value; `get substrate` prints <kind>:<gpu>
nsight session config <name> set <field> <value>     # change a field or a limit
nsight session config <name> set environment <image> [--no-image-check]
nsight session config <name> add constraints <text>  # append one constraint
nsight session config <name> unset <field>           # clear a field, or remove a limit
nsight session config <name> check                   # exit 0 when the baseline can start
nsight session config <name> fields                  # every field, who may write it, what it holds
nsight session config <name> meters                  # the meters a cost budget can name
```

Examples:

```sh
nsight session config brave-quiet-river set commands.gate 'bash gate.sh'
nsight session config brave-quiet-river set substrate modal:h200
nsight session config brave-quiet-river set limits.max_cycles 40
nsight session config brave-quiet-river set limits.cost_usd.inference 50
nsight session config brave-quiet-river unset limits.cost_usd.modal
```

- `set constraints <text>` replaces the whole list with one constraint; `add constraints`
  appends.
- `set environment` checks the image in its registry, as `create` does; `--no-image-check` skips
  that.
- `check` names every field the baseline still needs. Use it in a script before relying on a
  headless session to start its loop without asking.
- After the baseline, every change to a field is recorded in the session's event log and listed
  by `nsight session summary`. A limit change takes effect at once.

## Writing the gate

The gate (`commands.gate`) runs after every change; a change is kept only when the gate exits 0.
It is what makes the session's results trustworthy, so write it before you start.

- **Check the answer.** Compare the output against a reference, with the tolerance you accept.
  A gate that passes whenever the program does not crash lets wrong code through.
- **Use a script for more than one step.** Commit `gate.sh` to the repository, start it with
  `set -euo pipefail` so any failed step fails the gate, and set the gate to `bash gate.sh`. When
  you describe a multi-step gate at intake, the orchestrator writes it to `nsight_gate.sh` for
  you.
- **Keep checks apart from the code being changed.** The gate's files are the files the gate
  command names, the files those files name, and every file a hardening cycle changed (a cycle
  that makes the gate stricter). Only the baseline and hardening cycles may change them. A
  `gate.sh` that runs `nvcc kernel.cu` makes `kernel.cu` a gate file, which no ordinary cycle may
  then change. Have the script call a build target or run a binary the build made, and keep test
  sources and reference data in files of their own.
- **Cover the size you care about.** The gate decides correctness for every problem size the
  benchmark runs, so test at least that size.

```sh
#!/usr/bin/env bash
# gate.sh: the kernel's output must match the CPU reference within 1e-5
set -euo pipefail
./build/conv1d --input tests/input.bin --output out.bin
python3 tests/compare.py out.bin tests/reference.bin --rtol 1e-5
```

The gate runs as a job on the session's GPU, in the environment image, from the repository's
root, on the tree the build made.

## Writing the benchmark

The benchmark (`commands.bench`) runs the workload and prints the number the goal is about: time
per iteration, throughput. The verify role runs it on the last accepted commit and the new one,
alternating them over several rounds, to measure each change. Make it run at least the problem
size the gate checks. Leave it out when the gate already prints the number, or when the goal has
nothing to measure.

## Limits: max_cycles

`limits.max_cycles` (`--max-cycles`) bounds the cycles after the baseline. Every cycle started
counts, including one whose change was reset or rejected; the close-out does not.

At the limit the cycle in flight finishes, and the loop pauses before the next. The orchestrator
tells you, in the session and by email when [notifications](notifications.md) are set up, and
waits. Then either:

- **Continue:** raise the limit, then tell the agent to go on.

  ```sh
  nsight session config <name> set limits.max_cycles 50
  ```

  If you are attached, type in the session. If the session is detached or stopped,
  `nsight session resume <name>` and tell it.
- **Close out:** tell the agent to close the session out. It runs the final measurement and
  review without another cycle.

The roles are not shown the limit. Only the propose role is told how many cycles remain, in the
last `max(2, 10%)` of them, so it can choose its final changes.

## The Codex backend

`nsight session create --backend codex` runs Codex instead of Claude Code, through the provider
you chose with `nsight configure codex`. The orchestrator, roles, loop, hooks and limits are the
same. A session keeps its backend for `resume` and `review`.

What differs:

- Codex asks its questions as plain text in the session; answer by typing.
- Its footer shows the branch, model and reasoning effort, context use and run state.
- Its conversations are in `~/.nsight-sessions/<name>/.nsight/codex/sessions/`, one
  `rollout-*.jsonl` per thread; `nsight session share` includes them.
- `nsight session summary` reports its spend and tokens from the inference meter, and its times,
  turns, tools, subagents and reasoning effort from those conversations.
