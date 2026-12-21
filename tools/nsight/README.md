# Nsight AI Agent

Nsight AI Agent runs a coding agent (Claude Code or Codex) on a CUDA project inside a locked-down
container and lets it work toward a goal you set: make this kernel faster, port this code to the
GPU, harden this test. The agent builds, profiles and measures on a real GPU, commits each
verified improvement to a branch of its own, and stops when the goal is met. You review the
branch and accept it into your repository.

```sh
nsight session create ~/src/my-cuda-app --environment nvcr.io/nvidia/cuda:13.2.1-devel-ubuntu24.04
# ... the agent profiles, changes, measures and commits on branch nsight/<name> ...
nsight session review <name>
nsight session accept <name>      # fetch the branch into your repository
```

## How it works

**A session** is one agent working on its own clone of your repository, on branch
`nsight/<name>`. Your checkout is untouched until you run `nsight session accept`.

**The loop.** When a session starts, its orchestrator reads the repository and asks you for what
it needs: the goal and when it is done, how to build, the *gate* (the command that decides
whether a change is correct), an optional benchmark, any constraints, and where GPU work runs.
It records the untouched code as the baseline, then works in cycles. Each cycle runs four roles,
each a fresh subagent:

| Role | Does |
|---|---|
| propose | picks one change, or declares the goal met |
| apply | makes the change, builds it, runs the gate, and commits it or resets it |
| verify | measures the committed change again, independently |
| adversary | audits that measurement and the change; a change it rejects is reverted |

A cycle either advances the code, restructures it without changing what it computes, or makes
the gate stricter. When the loop is done the session measures the starting point against the
final branch, reviews the work, and tells you (by email, when you set it up).

**Isolation.** The agent runs in a rootless podman pod with no capabilities. Its only route to
the network is a proxy that allows the model provider's API and the hosts you add. The model
credential stays in the proxy container; the agent never sees it. The agent never gets the GPU
either: builds, benchmarks and profiles run as *jobs* in containers outside it, on a GPU
*substrate*.

**Substrates.** A substrate is where jobs run. `local` uses this machine's NVIDIA GPU. `modal`
rents a cloud GPU from [Modal](https://modal.com), billed to your Modal account. Each job runs
in the session's *environment*: a container image you name, such as a CUDA devel image, with
Nsight Systems and Nsight Compute added beside it.

## Requirements

- **Linux** (x86_64 or aarch64) or **macOS**.
- **podman 4.9 or newer.** `make install` installs it on Debian and Ubuntu (apt, with sudo) and on
  macOS (Homebrew, which must be installed first). Ubuntu 24.04's podman is 4.9.3; Ubuntu
  22.04's is too old, so install a newer one from [podman.io](https://podman.io/docs/installation).
- **Python 3.11 or newer**, first on `PATH`.
- **git 2.32 or newer** (2.44 or newer recommended), with your `user.name` and `user.email` set.
- **rsync**.
- **A model credential**: an Anthropic API key or `claude setup-token` token for Claude Code; an
  OpenAI API key or a ChatGPT login for Codex; or an OpenRouter key for either.
- **A GPU to run jobs on**, one of:
  - this machine's NVIDIA GPU (Linux only), with its driver and the
    [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html);
  - a [Modal](https://modal.com) account.

`make install` downloads Nsight Systems, Nsight Compute and `ccache` while it builds, so it needs
network access.

## Install

```sh
git clone <this-repository> nsight-ai-agent
cd nsight-ai-agent
make install
```

Run it as your own user, not as root and not with `sudo`: it asks for `sudo` itself where it needs
it, and the images, the `nsight` command and `~/.nsight` go in the home of whoever runs it.

`make install` installs podman if it is missing, builds the agent and proxy images, builds the
profiler tools bundle in `~/.nsight/tools/`, and installs the `nsight` command to `~/.local/bin`.
If `~/.local/bin` is not on your `PATH`, add it in your shell's startup file (`~/.bashrc`, or
`~/.zshrc` on macOS):

```sh
export PATH="$HOME/.local/bin:$PATH"
```

Check the install (the images, a session pod, the network confinement and the credential proxy):

```sh
make verify
```

## Set up

Choose the agent's model provider and store its credential:

```sh
nsight configure claude     # Claude Code: Anthropic or OpenRouter
nsight configure codex      # Codex: ChatGPT login, OpenAI or OpenRouter (only for --backend codex)
```

Set up at least one GPU substrate:

```sh
nsight configure local      # check this machine's GPU; prints the commands that fix what is missing
nsight configure modal      # store a Modal API token
```

Then check that everything is ready:

```sh
nsight configure
```

```
Host: ready
  podman        ok           podman version 4.9.3
  session pod   ok           podman starts one
  images        ok           nsight-agent-base, nsight-proxy
  tools bundle  ok           built

Model providers: claude
  claude        ok           anthropic / api-key
  codex         not set      nsight configure codex

GPU substrates: local
  local         ok           1 GPU: NVIDIA RTX PRO 6000 Blackwell Workstation Edition
  modal         not set      nsight configure modal

Services: optional, none configured
  notify        not set      nsight configure notify

Ready: claude sessions on local.

Change a setting: nsight configure <name>.
```

A row that is not `ok` names the command that sets it up or fixes it. `nsight configure` exits 0
when a session can be created.

[Configuring](docs/guide/configure.md) covers providers, credentials and price overrides;
[Local GPU jobs](docs/guide/local-gpu.md) and [Modal](docs/guide/modal.md) cover the substrates.

## Setting up a session

A session needs seven things from you. The orchestrator asks for any you have not given, or you
write them in a spec file up front.

| What | Spec field | What it must be |
|---|---|---|
| Environment | `environment` | A container image in a registry, holding your project's toolchain |
| Build | `commands.build` | The command that builds the project, or `none` |
| Gate | `commands.gate` | The command that decides whether a change is correct |
| Benchmark | `commands.bench` | Optional: the command that measures what the goal is about |
| Goal | `goal.objective`, `goal.done_when` | What to achieve, and when to stop |
| Constraints | `constraints` | Rules every change must keep |
| Substrate | `substrate` | Where jobs run: `local`, or `modal:<gpu>` |

**The environment** is the image every build, gate, benchmark and profile runs in. It needs the
CUDA toolkit (`nvcc`), `bash`, `tar` and `timeout`; a CUDA devel image such as
`nvcr.io/nvidia/cuda:13.2.1-devel-ubuntu24.04` has them all. For your project's own libraries
and packages, build an image `FROM` one, push it to a registry, and name it with its registry
(`docker.io/...`, `nvcr.io/...`); an image that exists only on this host cannot be used. A
`local` job runs the image for this machine's CPU architecture (`linux/arm64` on an Arm host);
`modal` runs `linux/amd64`. The agent cannot install anything while it works: a missing
dependency means a new image.

**The build** runs in the environment with no GPU and no network, from the repository's root.
It builds for the GPU the session runs on, which it finds in `NSIGHT_CUDA_ARCH` (`90` for an
H100). Each version of the code is built once and the build is kept, so the gate and the
benchmark reuse it. Give `none` when there is nothing to build.

**The gate** runs after every change; a change is kept only when the gate exits 0. Make it a
real check of the output against a reference, with the tolerance you accept, so it fails on a
wrong answer and not only on a crash. Put a gate of more than one step in a script in the
repository (`bash gate.sh`, starting with `set -euo pipefail`). The gate's files are the files
its command names, the files those name, and any file a cycle that made the gate stricter
changed; only such a cycle may change them. Keep checks in files of their own, apart from the
code being changed: a `gate.sh` that runs `nvcc kernel.cu` makes `kernel.cu` a gate file, which
no ordinary cycle may then change.

**The benchmark** runs the workload and prints the number the goal is about (time per
iteration, throughput). It runs at least the problem size the gate does. Leave it out when the
gate already gives the number, or the goal has nothing to measure.

**The goal** says what to achieve in your words ("the convolution kernel at least 2x faster",
"port the solver loop to the GPU") and when the session is done ("2x reached", or "no
worthwhile change remains"). Only the orchestrator sees it; each role gets one task at a time.

**Constraints** are rules every change keeps: files not to touch, a precision tolerance,
techniques not to use.

**The substrate** is where jobs run: `local` for this machine's GPU, or `modal:<gpu>` for a
Modal GPU (`modal:h100`).

The build, gate, benchmark, constraints and substrate freeze when the session records its
baseline. After that only you change them, with `nsight session config <name> set`.

A spec file gives them all at once, and a session with one can start without asking anything:

```yaml
# run.yaml
goal:
  objective: maximize Melems/s on the benchmark without changing the output
  done_when: no worthwhile change remains
commands:
  build: make
  gate: make test
  bench: ./bench
constraints:
  - edit only kernel.cu
substrate: local
environment: nvcr.io/nvidia/cuda:13.2.1-devel-ubuntu24.04
limits:
  max_cycles: 30
  cost_usd:
    inference: 20         # USD of model traffic
```

```sh
nsight session create ~/nsight-demo --spec run.yaml --no-intake
```

Every field also has a flag (`--gate`, `--goal`, `--substrate`, ...), which wins over the file.
`--no-intake` refuses to start when the spec lacks something the session needs, instead of
asking. [Sessions](docs/guide/sessions.md) lists every field and flag.

## Your first session

`demo/` holds a deliberately slow CUDA convolution and a benchmark with a correctness check. Make
it a repository of its own and start a session on it:

```sh
cp -r demo ~/nsight-demo
git -C ~/nsight-demo init -q && git -C ~/nsight-demo add . && git -C ~/nsight-demo commit -qm "naive conv1d"
nsight session create ~/nsight-demo --environment nvcr.io/nvidia/cuda:13.2.1-devel-ubuntu24.04
```

The orchestrator asks for the goal, the commands and the substrate, then starts the loop. Answer
in plain language: "make the convolution faster; build with `make`, the gate is `make test`, the
benchmark is `./bench`".

- **Detach** with `ctrl-\ ctrl-q`. The agent keeps running; a dropped terminal or SSH connection
  detaches the same way.
- **Reattach** with `nsight session resume <name>`. On a stopped session, `resume` starts the
  agent again where it left off.
- **Follow progress** with `nsight session summary <name>`: what the session is doing, its spend,
  tokens and tool use.
- **Review** with `nsight session review <name>`: the diff and an analysis of it.
- **Accept** with `nsight session accept <name>`: fetches branch `nsight/<name>` into your
  repository. Merge it as you would any branch.

## Sessions

```sh
nsight session create <repo> --environment <image>  # clone, name the session, start the agent
nsight session ls                                   # every session: source, alias, goal, times
nsight session resume <name>                        # reattach, or restart a stopped session
nsight session summary <name>                       # status, spend, tokens, tool use
nsight session review <name>                        # the diff and an analysis of it
nsight session accept <name>                        # fetch nsight/<name> into your repository
nsight session inject <name> <path>                 # copy files into the session's clone
nsight session share <name>                         # bundle the session's traces and records (.tar.gz)
nsight session rm <name>                            # delete a session (--force if it is running)
nsight session alias <name> <alias>                 # give a session a second name
nsight session config <name>                        # show or change the session's settings
```

`nsight help session` lists every verb, and each takes `--help`. Session names are generated
(`brave-quiet-river`) and never change; an alias gives a session a name of your own.

`--headless` creates a session without attaching your terminal to the agent; attach later with
`nsight session resume <name>`. Everything else about the session is the same.

**Limits and budgets** are yours alone; the agent cannot change them. `max_cycles` pauses the
loop after that many cycles. A cost budget (`--cost-budget inference=20`) stops new work once a
meter's spend reaches it: no new subagents and no new paid jobs. Work already running finishes,
so spend can pass the budget; for a hard ceiling, set a spend limit with your model provider and
on your Modal workspace. See [Cost budgets](docs/guide/cost-budgets.md).

**Large read-only data** (model weights, datasets) goes in with `--mount <host>[:<container>]`,
always read-only. The network allowlist does not include package registries or model hubs:
download on the host and mount the result.

## Security model

| Layer | What it does |
|---|---|
| Network | The proxy container installs an iptables rule that drops the agent's traffic except to the proxy, which allows only the model provider's host, hosts an installed integration adds, and hosts you add with `nsight allowurl`. |
| Credentials | The model credential (and any integration's) is mounted into the proxy container alone. A proxy there adds it to the agent's requests; the agent holds a placeholder. |
| Privilege | Rootless podman. The agent runs as a non-root user with every capability dropped and `no-new-privileges`, so it cannot change the network rule. |
| Filesystem | The agent sees its session's clone and the paths you `--mount`, read-only. |
| GPU jobs | The agent never gets the GPU. A `local` job runs on the host in a container with no network and no capabilities; a `modal` job runs in a Modal Sandbox with no network. |
| Your repository | Changes reach it only through `nsight session accept`. Host-side git on the clone runs with its hooks, filters and configured programs disabled. |
| Resources | The agent container is limited to 4 GiB of memory, 4 CPUs and 2048 processes by default. |

Not protected: data the agent sends to an allowed host, such as the model provider.

[Network](docs/guide/network.md) covers `nsight allowurl`, per-session allowlists, and the log of
every host a session asked for.

## More

| Guide | Covers |
|---|---|
| [Configuring](docs/guide/configure.md) | model providers, credentials, presets, prices |
| [Sessions](docs/guide/sessions.md) | the spec, `session config`, gates, headless start, Codex |
| [Cost budgets](docs/guide/cost-budgets.md) | meters, budgets, how inference spend is measured |
| [Environments and jobs](docs/guide/environments-and-jobs.md) | environment images, `nsight-run`, builds, mounts |
| [Local GPU jobs](docs/guide/local-gpu.md) | `nsight configure local`, GPU counters, job limits |
| [Modal](docs/guide/modal.md) | token, GPUs, prices, time limits |
| [Network](docs/guide/network.md) | the allowlist and the egress log |
| [Email notifications](docs/guide/notifications.md) | `nsight configure notify` |
| [Knowledge domains](docs/guide/knowledge-domains.md) | shipping your project's own facts to the agent |
| [Integrations](integrations/README.md) | what an integration adds, and how to write one |

`nsight configure help` lists the integrations installed on this host; each has a README in
`integrations/<name>/`.

## Updating and uninstalling

After pulling a new version, rebuild and reinstall, then restart running sessions (quit the
agent, then `nsight session resume <name>`):

```sh
git pull && make build && make reinstall
```

`make uninstall` removes the `nsight` command and the images. Your sessions (`~/.nsight-sessions/`)
and settings and credentials (`~/.nsight/`) stay; remove those directories yourself to delete them.

## Development

The unit tests run without podman, a GPU or the network. They need [uv](https://docs.astral.sh/uv/)
and Python 3.12 or newer:

```sh
uv run tests/run                            # every suite
uv run tests/run integrations/local/tests   # one suite
```

## External materials and license

Nsight AI Agent does not bundle the software it uses. Builds and installs download container images,
Python packages and the agent CLIs, and sessions call the model provider and, if you choose one, a GPU
service such as Modal. Review the Dockerfiles and install commands before you run them. Some host
setup steps need administrator privileges, and model-provider and GPU-service use is billed to your
own accounts. Each external component stays under its own terms; `THIRD_PARTY_LICENSES.txt` keeps
the license texts of the Python dependencies.

The license for this software is the `LICENSE` file in the root of this repository; see also
`CONTRIBUTING.md` and `SECURITY.md` there.

NOTICE AND DISCLAIMER: This software automatically retrieves, accesses or interacts with external materials. Those retrieved materials are not distributed with this software and are governed solely by separate terms, conditions and licenses. You are solely responsible for finding, reviewing and complying with all applicable terms, conditions, and licenses, and for verifying the security, integrity and suitability of any retrieved materials for your specific use case. This software is provided "AS IS", without warranty of any kind. The author makes no representations or warranties regarding any retrieved materials, and assumes no liability for any losses, damages, liabilities or legal consequences from your use or inability to use this software or any retrieved materials. Use this software and the retrieved materials at your own risk.
