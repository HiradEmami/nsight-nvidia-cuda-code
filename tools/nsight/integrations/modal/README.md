# modal

The `modal` integration adds the `modal` substrate: jobs run in [Modal](https://modal.com)
Sandboxes with no network, billed to the operator's Modal workspace. Each session gets its own
broker on the host. The broker holds the operator's Modal token; the agent never sees it. For
setup, GPUs, prices and limits, see [Modal](../../docs/guide/modal.md).

The integration declares the `modal` meter, which its broker charges with each Sandbox's
estimated cost and checks against the session's `limits.cost_usd.modal` budget. It has its own
Python environment, `~/.nsight/modal/venv`, holding the `modal` package that
`host/requirements.txt` names; `nsight configure modal` makes it, and the broker runs under it.

```
integration.toml        the descriptor: session helper, `nsight configure modal`, broker state
                        (~/.nsight/modal/sessions/<name>/), the `modal` kind, the meter, status
host/
  requirements.txt      the packages of the integration's Python environment
  broker                launcher for one session's broker (code in nsight_modal/broker.py)
  configure             `nsight configure modal [--secret-stdin] [--no-check]`: makes the
                        environment, checks the token with Modal, saves it
  status                the `modal` row of `nsight configure`: token saved and environment
                        present; it does not ask Modal
  session               starts, stops, removes and reports the broker beside the session's
                        pod; `remove` runs the broker with --forget, which deletes the session's
                        kept images and compiler-cache Volume on Modal
  nsight_modal/
    substrate.py        the substrate: the pin, admission (no host mounts), the build and run
                        phases, cost of each Sandbox, forget
    sdk.py              the transport, the one module that imports `modal`; the GPU list,
                        list prices, Sandbox rates and limits
    wrapper.py          what a phase runs inside its Sandbox
    credential.py       the token: load, validate, check with Modal, save
    broker.py           the broker's entry point
    ncu-shim            replaces the bundle's `ncu` in the pinned image, adding
                        --clock-control none
tests/                  unit tests against a fake Modal
                        (`uv run tests/run integrations/modal/tests`)
```

GPU prices are constants in `nsight_modal/sdk.py` (`GPUS`, list USD per second, charged at
`SANDBOX_MULTIPLIER` times list) beside the CPU and memory rates; update them there when Modal's
prices change. See [integrations/](../README.md) for the descriptor and for writing a substrate.
