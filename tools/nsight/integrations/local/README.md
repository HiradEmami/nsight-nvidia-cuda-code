# local

The `local` integration adds the `local` substrate: jobs run on this machine's NVIDIA GPU. Each
session gets its own broker on the host, which runs every build and run phase as a rootless podman
container of the session's environment image, with no network and no capabilities. The agent's
container never gets the GPU. For setup and use, see
[Local GPU jobs](../../docs/guide/local-gpu.md).

The integration has no credential, no meter and no Python environment of its own. It runs on
Linux only; on a host without a GPU and a CDI spec for its driver, a session starts no `local`
broker.

```
integration.toml        the descriptor: session helper, `nsight configure local`, broker state
                        (~/.nsight/local/sessions/<name>/), the `local` kind, status
host/
  broker                launcher for one session's broker (code in nsight_local/broker.py)
  configure             `nsight configure local [--image REF]`: the host check, step by step,
                        ending in one end-to-end job; prints the fix for the first step not ready
  status                the `local` row of `nsight configure`: the same checks without the job
  session               starts, stops, removes and reports the broker beside the session's pod
  nsight_local/
    substrate.py        the substrate: the pin, admission, the build and run phases
    hostcheck.py        what the host needs, in the order configure walks it
    podman.py           the argv of a job phase's container (mounts, tmpfs, limits, CDI device)
    podman_cli.py       podman calls and a container's life
    image.py            the pin's image pull, digest, and limit checks
    cache.py            the per-image compiler cache
    hostfacts.py        the GPUs and the operator's mounts, read fresh on every request
    gpu.py              the Tegra container runtime (crun) for GPU job containers
    log.py              the broker's log
tests/                  unit tests (`uv run tests/run integrations/local/tests`), plus opt-in
                        hardware checks: gpu-compat-test.py and job-isolation-test.sh
```

The broker is the core's `nsightbrokers.broker.Broker` on `nsight_local.substrate`; the wire,
build plan, kept builds and job records are the core's. See [integrations/](../README.md) for
the descriptor and for writing a substrate, which starts from this one.
