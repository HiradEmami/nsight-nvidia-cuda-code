# Modal

The `modal` substrate runs a session's jobs on a cloud GPU rented from [Modal](https://modal.com)
and billed to your Modal workspace. This page covers storing a Modal token, choosing a GPU, what
jobs cost, their time limits, and what a session leaves on Modal. For what a substrate is, see
the [README](../../README.md).

## Set up

1. In the Modal dashboard, create an API token under **Settings, API Tokens**. A token made for
   Nsight AI Agent alone can be revoked without touching your own.
2. Set a spend limit for the workspace under **Settings, Usage and Budgets**. It is the only hard
   ceiling on what Modal jobs spend.
3. Store the token:

```sh
nsight configure modal                     # asks for the token id (ak-...) and secret (as-...)
printf '%s\n%s\n' "$ID" "$SECRET" | nsight configure modal --secret-stdin
```

| Flag | Does |
|---|---|
| `--secret-stdin` | Reads the token id from the first line of standard input and the secret from the second. Required without a terminal. |
| `--no-check` | Saves the token without asking Modal whether it accepts it. |

Before saving, `nsight configure modal` asks Modal whether it accepts the token:

- Modal refuses it: nothing is saved. Check the id and secret and run the command again.
- Modal does not answer within 15 seconds: the token is saved with a warning.
- Modal accepts it: the token is saved, and the command names its workspace.

The token id and secret are each 8 to 200 characters of letters, digits, `_`, `.` and `-`.
`nsight configure modal` and the session's broker read only the token you store here, never
`MODAL_TOKEN_*` variables or `~/.modal.toml`.

The first `nsight configure modal` makes the integration's own Python environment,
`~/.nsight/modal/venv`, with the `modal` package. Making it downloads from the Python package
index, so the host needs access to it. When the environment cannot be made, the command says why
and saves nothing; fix the cause and run it again.

Sessions pick up a new or changed token when they next start or resume. `nsight configure` shows
`modal  ok` once the token and the environment are in place.

### Where it is stored

| Path | Holds |
|---|---|
| `~/.nsight/credentials/modal/modal.json` | The token (directory mode `0700`, file `0600`) |
| `~/.nsight/modal/venv/` | The integration's Python environment |
| `~/.nsight/modal/sessions/<name>/` | One session's broker state: its log (`broker.log`), pin, job records, kept-image index |

The token stays on the host. Only the session's Modal broker uses it; the agent never sees it.

## Choose a GPU

Name the GPU in the session's substrate as `modal:<gpu>`, with the `--substrate` flag or the spec:

```sh
nsight session create ~/src/app --environment <image> --substrate modal:h100
```

```yaml
substrate: modal:h100
```

A session runs every job on that one GPU. The session accepts any short lower-case name at
create; the name is checked against the list below only when the agent first pins the
environment, which then fails with `gpu '<name>' is not offered here` and the list. Check the
spelling before you start.

The hourly prices below are computed from the rates in the integration's code. A Sandbox's GPU is
charged at three times Modal's list price (Modal's non-preemptible rate); a run Sandbox's cores
and memory add $0.95 an hour at the default size of 4 cores and 16 GiB.

| GPU | CUDA architecture | List price (USD/h) | GPU charge, 3x list (USD/h) | With cores and memory (USD/h) |
|---|---|---|---|---|
| `t4` | 75 | 0.59 | 1.77 | 2.72 |
| `l4` | 89 | 0.80 | 2.40 | 3.35 |
| `a10` | 86 | 1.10 | 3.30 | 4.26 |
| `l40s` | 89 | 1.95 | 5.85 | 6.81 |
| `a100-40gb` | 80 | 2.10 | 6.30 | 7.25 |
| `a100-80gb` | 80 | 2.50 | 7.50 | 8.45 |
| `h100` | 90 | 3.95 | 11.85 | 12.80 |
| `h200` | 90 | 4.54 | 13.62 | 14.57 |
| `b200` | 100 | 6.25 | 18.75 | 19.70 |

These rates are fixed in the integration. When Modal changes its prices, the estimates on this
page and in a session differ from your bill; the Modal dashboard shows what you are charged.

Builds target the GPU's CUDA architecture (`NSIGHT_CUDA_ARCH`) and a generic x86-64-v3 CPU
(`NSIGHT_CPU_ARCH`).

## The environment on Modal

Modal runs `linux/amd64` only, so the session's environment image needs an amd64 variant. Modal
pulls the image itself with no registry login: the image must be public.

At the pin, Modal builds the environment into an image and a CPU Sandbox unpacks the profiler
tools bundle into it. The first pin of an image takes minutes. The pin checks nothing about the
environment: a job that needs a tool the image lacks fails with that tool's own error. See
[Environments and jobs](environments-and-jobs.md) for building an image.

## Time limits

Each job has two phases, each in its own Modal Sandbox with no network:

| Phase | Runs on | Limit |
|---|---|---|
| build | a CPU Sandbox, 8 cores and 16 GiB | 125 minutes |
| run (gate, benchmark, profile) | a GPU Sandbox, 4 cores and 16 GiB, plus the GPU | 60 minutes by default; at most 24 hours |

The agent sets a job's run limit with `nsight-run ... --time-min N`. A value above 1440 (24
hours) is cut to 1440. A phase that reaches its limit ends, and the job reports that it reached
its time limit.

Environment variables set the broker's limits. The broker takes them from the environment of the
`nsight session create` or `nsight session resume` that starts it, so export them in that shell
first. A value that is not an integer stops the broker from starting.

| Variable | Default | Sets |
|---|---|---|
| `NSIGHT_MODAL_DEFAULT_TIME_MIN` | `60` | A job's run limit, in minutes, when the agent gives no `--time-min`. The 24-hour maximum stays. |
| `NSIGHT_MODAL_BUILD_CPUS` | `8` | Cores of a build Sandbox |
| `NSIGHT_MODAL_BUILD_MEM_MB` | `16384` | Memory of a build Sandbox, in MiB |
| `NSIGHT_MODAL_RUN_CPUS` | `4` | Cores of a run Sandbox |
| `NSIGHT_MODAL_RUN_MEM_MB` | `16384` | Memory of a run Sandbox, in MiB |
| `NSIGHT_MODAL_KEPT_IMAGES` | `8` | How many images of builds the session keeps on Modal |
| `NSIGHT_MODAL_CREATE_WAIT_S` | `3600` | How long a job waits for Modal to start a Sandbox before it fails |

The sizes also set the cost estimate: a larger Sandbox costs more per hour.

Modal can take minutes to find a free GPU. A job waiting for one tells the agent so, and the
wait is not billed: the charge starts when the Sandbox starts.

## Costs

Each Modal job's summary carries `cost_usd_estimate`: what its build and run Sandboxes cost, from
how long each lived, at the rates above. The `modal` meter adds these up for the session; see
your spend with `nsight session summary <name>`. The figure is an estimate:

- A phase is charged when it ends, so the meter lags by the phase that is running.
- A Sandbox that cannot be stopped is charged to its own timeout, as Modal bills it until then.
- When a session's broker restarts, it stops the Sandbox a job left running and charges it until
  then.
- The pin's tools Sandbox (2 cores, 8 GiB, no GPU) is charged: at most $0.28 a pin. Modal's build
  of the environment image is not charged.

The most one job can cost is its build Sandbox's full life plus its run Sandbox's full life (each
phase's limit plus a few minutes for copying files in and out), at the default sizes:

| Part | Lives at most | Costs at most |
|---|---|---|
| build | 7,800 s (125 min + 5 min) | 7,800 s x $1.5195/h = $3.29 |
| run at the 60-minute default | 4,020 s (60 min + 2 min + 5 min) | 4,020 s x (GPU at 3x list + $0.9518/h) |
| run at the 24-hour maximum | 86,400 s | 86,400 s x (GPU at 3x list + $0.9518/h) |

| GPU | One job at the default limit | One job at 24 hours |
|---|---|---|
| `t4` | $6.33 | $68.65 |
| `l4` | $7.03 | $83.68 |
| `a10` | $8.05 | $105.45 |
| `l40s` | $10.89 | $166.62 |
| `a100-40gb` | $11.39 | $177.25 |
| `a100-80gb` | $12.72 | $206.02 |
| `h100` | $17.58 | $310.48 |
| `h200` | $19.56 | $352.99 |
| `b200` | $25.29 | $476.11 |

A job whose kept build Modal has expired builds again once, which adds at most one more build
($3.29).

A cost budget on the `modal` meter stops new jobs once the session's Modal spend reaches it; a
job already running finishes, so spend can pass the budget by up to one job. A pin made over
budget still runs its tools Sandbox. Set a budget with `--cost-budget modal=<usd>`; see
[Cost budgets](cost-budgets.md). For a hard ceiling, use the spend limit of your Modal workspace.

## Profiling with Nsight Compute

A Modal Sandbox cannot lock the GPU's clocks, so `ncu` in a Modal job runs with
`--clock-control none`. Profiles are taken at the clocks the GPU is running at. A command that
names its own `--clock-control` keeps it.

## Restrictions

- **No host mounts.** A Modal job sees no host directory. In a session created with `--mount`,
  the broker refuses every Modal job that runs a command; create the session without mounts to
  use Modal.
- **One job at a time.** The session's broker runs one job at a time and refuses a second while
  the first is in progress.

## Removing a session

`nsight session rm <name>` stops the session's Modal broker and deletes what the session keeps on
Modal:

- the kept images of its builds (at most `NSIGHT_MODAL_KEPT_IMAGES`, each holding up to 8 builds);
- its compiler-cache Volume, `nsight-builds-<name>`.

Anything Modal would not delete is named in the output; delete it from the Modal dashboard.
Keep Modal configured (`nsight configure` shows `modal  ok`) until you have removed every session
that used it: without a working token and environment, `nsight session rm` deletes nothing on
Modal. Kept images left on Modal expire there after 7 days; the Volume stays until you delete it.
