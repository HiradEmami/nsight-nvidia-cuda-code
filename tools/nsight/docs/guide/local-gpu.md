# Local GPU jobs

The `local` substrate runs a session's jobs on this machine's NVIDIA GPU, each in a container of
the session's environment on the host. This page covers checking and fixing the host with
`nsight configure local`, GPU performance counters, how local jobs are confined and limited,
and where their state lives. [Environments and jobs](environments-and-jobs.md) covers what a
job is and what the environment image needs.

Local jobs need Linux. macOS has no local jobs: sessions there run on another substrate.

## Checking the host

```sh
nsight configure local
```

It checks the host in order and changes nothing. A step that is not set up, or is broken, stops
the walk: the steps after it depend on it and show as "not checked". Under the table,
"To fix <step>" lists the commands that fix it, numbered in the order to run them. Run them,
then run `nsight configure local` again.

```
  nsight configure local: this machine's GPU for local jobs

  GPU                ok           driver 580.95.05, 1 GPU: NVIDIA H100 80GB HBM3
  podman             ok           rootless, podman version 4.9.3
  container toolkit  ok           1.18.0
  GPU spec           not set      no CDI spec for the GPU (/etc/cdi/nvidia.json,
                                  /etc/cdi/nvidia.yaml, /var/run/cdi/nvidia.json,
                                  /var/run/cdi/nvidia.yaml), so podman cannot give a job the GPU
  GPU counters       -            not checked until GPU spec is fixed
  end-to-end job     -            not checked until GPU spec is fixed

  To fix GPU spec, run:
    1. sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml
    Run it again after every driver update (a toolkit of 1.18 or newer does this itself: its
    nvidia-cdi-refresh service).

  Then run: nsight configure local
```

A step's state is `ok`, `limited` (works, with less), `not set`, `broken`, or `unavailable`
(this machine cannot run local jobs).

| Step | Ready when | What the fix is |
|---|---|---|
| GPU | Linux, and `nvidia-smi -L` lists a GPU | none: local jobs need an NVIDIA GPU and its driver |
| podman | podman answers, runs rootless, and is 4.9 or newer | `make deps` when podman is not installed; for rootful podman, podman that errors, or podman older than 4.9, the summary says what is wrong |
| container toolkit | `nvidia-ctk` is installed | the [NVIDIA Container Toolkit install guide](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html) |
| GPU spec | a CDI spec (`nvidia.json` or `nvidia.yaml` in `/etc/cdi` or `/var/run/cdi`) generated for the running driver, of a spec version this podman reads | the commands it prints: enable the toolkit's `nvidia-cdi-refresh` service when it is installed, else `sudo nvidia-ctk cdi generate`; a spec too new for podman 4.x gets an older-spec option, or install podman 5.2 or newer |
| GPU counters | the driver lets every user read GPU performance counters | the module option below; this step never stops the walk |
| end-to-end job | a container started as the broker starts a job builds a small kernel, runs it, captures it with `nsys` and reads one counter with `ncu` | `make build` when there is no tools bundle; `nsight configure local --image <reference>` when the image cannot be pulled; `sudo apt-get install crun` on Tegra; otherwise the job's last lines |

The fixes for the GPU spec, the counters and Tegra use `sudo`; `nsight configure local` never
runs them.

| Exit status | Meaning |
|---|---|
| 0 | ready (GPU counters may be missing) |
| 1 | not ready |
| 2 | usage error |

### The end-to-end job

The last step runs one job in `nvcr.io/nvidia/cuda:13.2.1-devel-ubuntu24.04`, pulling it when
the host does not have it. `--image <reference>` runs it in another image: give your session's
environment to check that it works on this host before a session pins it.

```sh
nsight configure local --image docker.io/<you>/<project>-env:1
```

The job needs the tools bundle (`make build`) and runs with 8 GiB of memory, 4096 processes and
a 10-minute limit.

### The `local` row of `nsight configure`

`nsight configure` shows the same checks in its `local` row, without running the job. A session
offers the `local` substrate, and starts a local broker, only when that row is `ok`. The row is
read again at every `nsight session create` and `resume`.

## GPU counters

Without access to the GPU's performance counters, local jobs build, run, benchmark and capture
with `nsys`, and `ncu` collects nothing. The agent sees `ncu` fail with `ERR_NVGPUCTRPERM` and
reports it to you as an environment fault.

Allowing them lets every user on this host read the GPU's performance counters. The fix
`nsight configure local` prints:

```sh
echo 'options nvidia NVreg_RestrictProfilingToAdminUsers=0' | sudo tee /etc/modprobe.d/nvidia-profiling.conf
```

When the initramfs loads the driver, also run `sudo update-initramfs -u` before rebooting.

The option takes effect when the driver loads again: reboot, or stop everything that holds the
GPU (`nvidia-smi` lists it; a desktop session counts) and reload the `nvidia` modules. Run
`nsight configure local` afterwards: the end-to-end job's `ncu` result is the final answer.

When the job's `ncu` reports `HARDWARE_BUSY`, the driver still holds the counters for a
profiler that is gone: stop what holds the GPU and reload the `nvidia` modules, or reboot.

## Tegra hosts

On Tegra hosts (Jetson, Thor), GPU jobs need `crun` installed:

```sh
sudo apt-get install crun
```

It is used for GPU job containers only; podman's default runtime and the agent's containers are
unchanged.

## How a local job is confined

Each phase of a job is a rootless podman container on this host:

| | Build phase | Run phase |
|---|---|---|
| GPU | no | yes |
| Network | none | none |
| Sees | the trees it builds, the compiler cache, the tools bundle | its own copy of each kept build, the compiler cache, the tools bundle, the session's read-only mounts |
| Writable scratch | `/tmp` (1 GiB), `/var/tmp` (1 GiB), `/run` (64 MiB), `/root` | the same |

- The job runs as root in the container, which rootless podman maps to your uid, with every
  capability dropped and `no-new-privileges`.
- `/root` is a memory-backed copy of the image's `/root`, sized to it plus 256 MiB.
- The scratch tmpfs count against the job's memory limit.
- Anything a job writes elsewhere (`/opt`, `/usr`) goes to the container's own layer, on this
  host's disk under `~/.local/share/containers/storage`, until the job ends.

Before a pin, and again at a restarted broker's first job, the broker checks that podman is
rootless and that it applies a job's memory and process limits. Rootless podman applies them
only when the cgroup v2 `memory` and `pids` controllers (and `cpu`, with a `cpus` setting) are
delegated to your user, as a systemd user session does. On a host that fails either check, the
pin and every job are refused with the reason.

## Limits

Fixed limits of every local job:

| Limit | Value |
|---|---|
| Run phase | 60 min (the agent may ask for less) |
| Build phase | 120 min |
| Processes | 4096 |
| A tree a job stages | 256 MiB of files |
| podman's own output kept per job | 1 MiB |
| The image's `/root` | 4 GiB, checked at pin |

`~/.nsight/local/config.json` sets the rest for every session on this host. It is read when a
session's broker starts (at `nsight session create` and `resume`):

```json
{"cache_cap": "40g", "builds_cap": "100g", "scratch_cap": "8g", "memory": "24g", "cpus": 8}
```

| Key | Bounds | Value | Default |
|---|---|---|---|
| `cache_cap` | a session's compiler cache (per environment image). A job that grows it past this is stopped and the cache emptied; `ccache` keeps itself under half | size | `10g` |
| `builds_cap` | a session's kept builds, the least recently used removed past it. A build that grows past it is stopped | size | `50g` |
| `scratch_cap` | a job's results while it runs | size | `2g` |
| `memory` | each job's memory | digits and `b`, `k`, `m` or `g`; `0` or `none` for no limit | 75% of the host's RAM |
| `cpus` | each job's CPUs (podman `--cpus`), at most the host's | a positive number | no limit |

A size is a number of bytes, or a number with `k`, `m`, `g` or `t` (powers of 1024). A job's
`NSIGHT_JOB_CPUS` is `cpus` rounded down, or the host's CPU count with no limit. With no memory
setting and an unreadable `/proc/meminfo`, jobs have no memory limit.

An unknown key or a bad value stops the broker from starting: the session then has no `local`
jobs, and the reason is in the broker's log (below).

## The first pin

The agent's first pin on `local` pulls the environment image and probes it. A large image can
take many minutes; the agent repeats the pin until it is done. Every later pin pulls again, so
an image pushed again under the same tag reaches the session at its next pin.

The pin measures the image's `/root`, which every job copies into memory at start. An image
with more than 4 GiB in `/root` is refused: keep tools and caches out of `/root` in the image.

## Where local state lives

Each session's broker keeps its state in `~/.nsight/local/sessions/<name>/`:

| Path | Holds |
|---|---|
| `broker.log` | the broker's log: why it did not start, or refused a pin or a job |
| `jobs/<job>.log` | podman's output for each job |
| `probe.log` | the last image probe's output |
| `builds/` | kept builds |
| `cache/<image>/` | the compiler cache, one directory per environment image |
| `scratch/` | jobs that are running |

`nsight session rm <name>` stops the broker, removes its job containers and deletes this
directory. Pulled environment images stay in podman's store (`podman image prune` removes unused
ones), and tools bundles stay in `~/.nsight/tools/`.

## Checking a host's GPU support (developers)

`integrations/local/tests/gpu-compat-test.py` checks a host's GPU support end to end without an
agent or any model calls: it starts a private broker, probes the image, and builds, tests and
benchmarks the `demo/` convolution, checking its `nsys` trace. Run it from a checkout, with the
image already pulled, a `--work` directory that does not exist yet, and the built tools bundle
for this host's architecture:

```sh
podman pull nvcr.io/nvidia/cuda:13.2.1-devel-ubuntu24.04
key=$(python3 -c 'import json, os; print(json.load(open(os.path.expanduser("~/.nsight/tools/current.json")))["key"])')
python3 integrations/local/tests/gpu-compat-test.py --source . \
  --tools ~/.nsight/tools/$key/arm64 --work /tmp/nsight-gpu-check --configure
```

Use `amd64` in `--tools` on an x86 host. `--configure` also runs `nsight configure local`'s
end-to-end job and records its GPU counters result. Without `--configure`,
`--device nvidia.com/gpu=<UUID>` limits the test to one idle GPU. The report is
`<work>/summary.json`.
