# Auditing a port step

## A slower step

A correct step that runs slower is judged by the mechanism the verification names from the
timeline ("Judging a regressing port step" in
`/usr/local/share/nsight/knowledge/gpu-port/residency.md`):

- residency cost with neighbours still on the host — the direction stays open;
- residency cost after the arrays are resident and the neighbours ported — the measurement
  names what still moves data every step;
- kernel time itself slower, transfers negligible — the device code is the cost.

A declared arc is a claim: the step is checked against the `ARC_EXPECT` of the brief's `ARC:`
block, and an arc whose step contradicts its declaration, or whose payoff step arrives without
the payoff, is abandoned rather than extended. A string of regressing steps is progress only
while each moves more of one coupled computation.

Onto a framework, a step that widens what the new code covers leaves the benchmark time
unchanged. It is judged against its arc: it covers what its `ARC_STEP` says, matches the
original program's outputs on those cases, and moves toward the benchmark case. Widening that
does not approach the benchmark case is not progress toward the objective.

## What the gate cannot see

- **Inactive code:** a term behind a coefficient that is zero in every case, a loop that runs
  once, a boundary branch no case selects. The proposal's `CHECKS:` names the input that drives it;
  a check shown to fail on a deliberately broken build is the evidence for it. Each gap is a
  coverage finding.
- **The original ran instead:** no device-ran marker or observed launch; results identical
  across configurations; no kernel in the profile — a switch that never reached one of the
  compiles, objects shared between build trees, or a gate or benchmark that ran the original
  program.
- **A self-comparison:** a CPU reference that dispatches to the device, giving a difference of
  exactly zero.
- **A defect inside the tolerance:** differences with structure (a face, a stride, a boundary
  row, growing with size or threads) rather than isolated threshold flips.
- **Reduced-accuracy flags** in a build whose results were compared.

Detail: `/usr/local/share/nsight/knowledge/gpu-port/reference/correctness.md`,
`/usr/local/share/nsight/knowledge/gpu-port/residency.md`, and
`/usr/local/share/nsight/knowledge/gpu-port/reference/measurement.md`.
