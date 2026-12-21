# Environments and jobs

This page covers the *environment*, the container image every build, gate, benchmark and
profile of a session runs in; the *tools bundle* each job gets beside it; how a job runs on a
substrate; read-only data mounts; and the resource limits of the agent's own container.

## The environment image

Every session names one environment with `--environment` (or `environment:` in the spec). The
agent's own container holds no project toolchain: everything a build or a run needs is in this
image, or in the repository.

### What the image must contain

| Requirement | Why |
|---|---|
| The CUDA toolkit (`nvcc`) | builds; a CUDA `-devel` image has it, a `-runtime` or `-base` image does not |
| `bash`, `tar`, `timeout` (coreutils) | every job runs its steps with them |
| `gcc` (optional) | without it, `NSIGHT_CPU_ARCH` is empty and builds get no CPU target |
| Your project's compilers, libraries and packages | the agent cannot install anything while it works |
| A build for each CPU architecture you run on | `local` pulls the host's (`linux/arm64` on an Arm host); `modal` pulls `linux/amd64` |
| At most 4 GiB in `/root` (`local`) | every local job copies `/root` into memory at start; a bigger one is refused at pin |

`nvcr.io/nvidia/cuda:13.2.1-devel-ubuntu24.04` meets every requirement and is published for both
`linux/amd64` and `linux/arm64`.

The reference must name its registry: `nvcr.io/...`, `docker.io/<user>/...`,
`docker.io/library/ubuntu:24.04` for a Docker Hub official image. A reference without a registry,
or one on `localhost`, is refused: an image that exists only in this host's podman store cannot
be an environment.

On `local`, a job runs as root inside its container (mapped to your uid, with no capabilities)
whatever the image's `USER`, and starts `bash`, not the image's `ENTRYPOINT`. Variables the
image sets with `ENV` apply to every job.

### Building and pushing your own

Start `FROM` a CUDA devel image, add what your project needs, and push it to a registry:

```dockerfile
# env.Dockerfile
FROM nvcr.io/nvidia/cuda:13.2.1-devel-ubuntu24.04
RUN apt-get update && apt-get install -y --no-install-recommends libfftw3-dev python3-pip \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /tmp/
RUN pip install --break-system-packages -r /tmp/requirements.txt
```

```sh
podman login docker.io
podman build -f env.Dockerfile -t docker.io/<you>/<project>-env:1 .
podman push docker.io/<you>/<project>-env:1
nsight session create ~/src/<project> --environment docker.io/<you>/<project>-env:1
```

To serve both architectures under one tag, build a manifest list and push it (building for the
other architecture needs emulation, such as `qemu-user-static`, or a host of that
architecture):

```sh
podman build -f env.Dockerfile --platform linux/amd64,linux/arm64 \
  --manifest docker.io/<you>/<project>-env:1 .
podman manifest push --all docker.io/<you>/<project>-env:1 docker://docker.io/<you>/<project>-env:1
```

Registry logins per substrate:

| Substrate | Pulls with |
|---|---|
| `local` | your `podman login` on this host; private images work |
| `modal` | no login: the image must be public |

Give every change to the image a new tag (`:2`, `:3`) and move the session to it with
`nsight session config <name> set environment` (below). A session keeps running the image it
pinned; pushing again under the same tag does not move it.

### The check at create

`nsight session create` asks the registry about the image (`podman manifest inspect`, with this
host's login; nothing is pulled) before it clones anything:

| Registry answer | Result |
|---|---|
| the image exists | create continues |
| no such tag or repository | refused: check the reference |
| access denied | refused: for a private image, run `podman login <registry>` and create again |
| registry unreachable | a warning; the first job pulls the image |

`--no-image-check` skips the question. Use it for an image this host cannot see but the
substrate can pull. `nsight session create` also refuses podman older than 4.9.

### Changing a session's environment

```sh
nsight session config <name> set environment docker.io/<you>/<project>-env:2
nsight session config <name> set environment docker.io/<you>/<project>-env:2 --no-image-check
```

It asks the registry the same question as create (`--no-image-check` goes last), records the new
image, and records the current tools bundle. The session's next job is refused until the agent
pins again; the refusal tells the agent to do so, and the pin fetches the new image.

The session's record is `~/.nsight/sessions/<name>/environment.json`
(`{"reference": ..., "tools": ...}`). The agent reads it at `.nsight/environment.json` and
cannot change it.

### What a pin does

A *pin* is the agent's `nsight-run pin`: it fixes the session's substrate and GPU and prepares
the environment there. Every pin fetches what the reference names at that moment, and every job
until the next pin runs that image.

| Substrate | At pin |
|---|---|
| `local` | pulls the image (always, with your login), pins it by digest, checks that podman is rootless and applies a job's memory and process limits, measures `/root`, and runs a probe once per image digest and tools bundle: the tools are there, and a small kernel is built, run and captured by `nsys`. The probe records the GPU's CUDA architecture and the CPU's target. |
| `modal` | Modal builds the image, and the tools bundle is unpacked into it. The CUDA architecture comes from the GPU type; nothing in the image is checked, so a missing tool shows when a job uses it. |

A first pin of a large image can take many minutes. The agent repeats `nsight-run pin` until it
prints the pin.

A pin fails, and nothing is pinned, when:

- the image has no build for the host's architecture (`local`): push one, or set an environment
  that has one;
- the registry refuses the login (`local`): run `podman login`;
- the probe fails: the image lacks the CUDA toolkit, `bash`, `tar` or `timeout`; the log is in
  `~/.nsight/local/sessions/<name>/probe.log`;
- `/root` in the image holds more than 4 GiB (`local`): keep tools out of `/root`.

## The tools bundle

Every job gets Nsight Systems (`nsys`), Nsight Compute (`ncu`) and `ccache` beside the
environment, at `/opt/nsight-tools`, first on `PATH`. The image needs none of them, and nothing
is installed into it.

- `make build` (and `make install`) builds the bundles from NVIDIA's public devtools package
  repository, at the Nsight versions the agent's image has, so every report a job writes opens
  in the agent. It builds one for `amd64` and one for `arm64` on any host.
- Bundles live in `~/.nsight/tools/<key>/<arch>/` (and `<arch>.tar.gz`), where `<key>` is
  `nsys-<version>-ncu-<version>-ccache-<version>`. `~/.nsight/tools/current.json` names the
  current key.
- A session records the current bundle when it is created and keeps it. When `make build`
  makes another bundle current, existing sessions still get theirs, and `nsight session resume`
  warns.
  To move a session to the current bundle, set its environment to the same image:

  ```sh
  nsight session config <name> set environment <the image it already has>
  ```

- A job whose session's bundle is not on the host is refused; the message says to run
  `make build`, then `set environment`.

## Jobs

Every build, gate, benchmark and profile is a *job* the agent runs with `nsight-run` on the
session's substrate. `nsight-run` is the agent's command, inside the session; you do not run it.
The agent never gets the GPU: jobs run outside its container, started by the session's
*broker*, a host process that `nsight session` starts and stops with the session.

### The build phase

Each job first builds the trees it runs on (the working tree, or one or more commits) with
`commands.build`:

- No GPU, no network, no host mounts. It runs from the repository's root.
- It builds for the GPU the session pinned: `NSIGHT_CUDA_ARCH` holds its compute capability
  without the dot (`90` for an H100), and `NSIGHT_CPU_ARCH` the CPU target `gcc -march=native`
  names on the GPU's machine. Each is set only when the pin found a value. Build for these,
  never `native` and never by detecting the GPU:

  ```sh
  cmake -B build -DCMAKE_CUDA_ARCHITECTURES=$NSIGHT_CUDA_ARCH ...
  nvcc -arch=sm_$NSIGHT_CUDA_ARCH ...
  ```

- `NSIGHT_JOB_CPUS` is the number of CPUs the job may use: use it for `make -j`.
- Each tree is built once and the build is kept: a later job on the same tree, from any role,
  reuses it.
- Compilers (`nvcc`, `gcc`, `g++`, `cc`, `c++`, `clang`, `clang++`) run through `ccache` with
  the session's compiler cache, which persists across jobs.
- Everything a run needs stays in the tree. A Python project installs into a venv in the tree
  (`python -m venv --system-site-packages .venv && .venv/bin/pip install -e .`): an install
  into the image's site-packages is gone when the run starts.

### The run phase

The command runs in its own copy of each tree's kept build, with the GPU, the tools bundle and
the session's read-only mounts, and no network. A run returns only what it writes under
`$NSIGHT_OUT`, plus each build's and run's log and exit code. What it writes in the tree is gone
with the job. The results land in the session's clone, where the agent reads them.

### Per substrate

| | `local` | `modal` |
|---|---|---|
| Build runs in | a container on this host, no GPU | a CPU Sandbox, 8 cores and 16 GiB |
| Run runs on | this host's GPU, in a container | a Modal GPU, in a Sandbox |
| Network | none | none |
| Longest run phase | 60 min | 1440 min (default 60) |
| Longest build phase | 120 min | 125 min |
| Kept builds | `~/.nsight/local/sessions/<name>/builds/`, least recently used removed past `builds_cap` | Modal images, which Modal expires after 7 days |
| Compiler cache | `~/.nsight/local/sessions/<name>/cache/<image>/` | the Modal Volume `nsight-builds-<name>` |
| Read-only mounts | bind-mounted into the run phase | refused (below) |

[Local GPU jobs](local-gpu.md) lists the local limits and how to change them;
[Modal](modal.md) covers GPUs, prices and time limits there.

## Read-only data mounts

Large data a session needs but that does not belong in git or the image (model weights,
datasets, checkpoints) goes in with `--mount` at create:

```sh
# a Hugging Face model cache, at a path of your choice
nsight session create ~/src/vllm-tune --environment docker.io/<you>/vllm-env:1 \
  --mount ~/.cache/huggingface/hub:/models/hub

# the container path defaults to the host path
nsight session create ~/src/train --environment nvcr.io/nvidia/cuda:13.2.1-devel-ubuntu24.04 \
  --mount /data/imagenet
```

- `--mount <host>[:<container>]`, repeatable, at most 16.
- Always read-only, in the agent's container and in jobs. There is no mode suffix.
- The host path must be an existing directory. It cannot be `/`, your home directory itself,
  or a directory inside or holding `~/.nsight` or `~/.nsight-sessions`.
- Neither path may contain `:` or `,`. The container path must be absolute.
- The container path defaults to the host path. Give one for a cache under your home
  directory: the host's `~` is not the agent's (`/home/nsight-user`) nor a job's.
- Mounts are recorded with the session and attached again at every `resume` and `review`.

Where jobs see them:

| Substrate | Mounts |
|---|---|
| `local` | bind-mounted read-only at the container path, in the run phase only; the build phase gets none |
| `modal` | not supported: a job that runs a command is refused while the session has mounts |

The proxy allowlist does not include package registries or model hubs, and jobs have no
network. Download on the host, mount the result, and run offline. For the Hugging Face cache
above, set `HF_HUB_CACHE=/models/hub` and `HF_HUB_OFFLINE=1` (with `ENV` in the environment
image, or in the run command) so it reads the mounted cache and never the network.

## The agent's resource limits

The agent's container runs with 4 GiB of memory (swap included), 4 CPUs and 2048 processes.
Builds, runs and profiles happen in jobs, outside it; its memory goes to the agent, its hooks,
git and any analysis it runs over job results. A process that pushes it past the memory limit
is killed by the kernel, the agent included: `nsight session resume <name>` restarts it.

`~/.nsight/config.json` changes the agent's limits for every session on this host. It is read
when a session starts or resumes:

```json
{"agent": {"memory": "8g", "cpus": 2, "pids": "none"}}
```

| Key | Value | Default |
|---|---|---|
| `memory` | a size: digits and `b`, `k`, `m` or `g` | `4g` |
| `cpus` | a positive number | `4` |
| `pids` | a positive integer | `2048` |

`"none"` removes a limit. An unknown key or a bad value stops the session from starting, with a
message naming it.

Rootless podman applies a limit only through a cgroup v2 controller delegated to your user
(`memory`, `cpu`, `pids`). A limit the host cannot apply is left out and `nsight` warns when the
session starts. List what this host delegates with:

```sh
podman info --format '{{.Host.CgroupControllers}}'
```

The proxy container has its own fixed limits (512 MiB, 1 CPU, 256 processes).
