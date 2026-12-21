# Attributing time to phases

A claim about a *phase* — its share of GPU time, or that a change made it faster — needs the
phase marked in the trace. NVTX ranges mark it; without them, mapping kernels to phases by name
and launch order is an inference, and it breaks wherever one kernel serves two phases or a phase
changes which kernels it launches.

- A report holds ranges only when the code marks them and the capture traced NVTX.
- With ranges, GPU time is attributed to each range, and the measured region's window — for
  timings and for averaging GPU metrics — is the range's start and end rather than an estimate.
- A range also scopes a capture, or a kernel profile, to one phase.

**Adversary:** a mechanism that claims a specific phase got faster, resting on phases inferred
from kernel names and order, is `judgment`-level for that claim — FLAG it at Q0, not REVERIFY:
re-measuring cannot add ranges the code does not have. When later cycles will keep attributing
time to phases, record a `process` finding that the phases need marking, addressed to `propose`.
